"""Tests pinning the 0.1.0 "paused worker is never resumed" bug and related fixes.

These tests signal only short-lived child processes that they spawn
themselves; worker discovery is always patched to that child.
"""
import errno
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from apple_silicon_memory_governor import cli, signals, state
from apple_silicon_memory_governor.config import GovernorConfig
from apple_silicon_memory_governor.policy import GuardController
from apple_silicon_memory_governor.state import (
    atomic_write_json, load_paused_state, save_paused_state)

SRC = str(Path(__file__).resolve().parents[1] / "src")
MOD = "apple_silicon_memory_governor"


def proc_state(pid):
    out = subprocess.run(["ps", "-p", str(pid), "-o", "state="],
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=False).stdout
    return out.decode("utf-8", "replace").strip()


def is_stopped(pid):
    return proc_state(pid).startswith("T")


def wait_for(predicate, timeout=90.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()


def assert_no_signal_sent(case, *mocks):
    """Liveness probes (signal 0) are fine; any real signal is not."""
    for mock in mocks:
        sent = [c for c in mock.call_args_list if c.args[1] != 0]
        case.assertEqual(sent, [])


def metrics(seg=0.0, swap=0.0, valid=True):
    return {"telemetry_valid": valid, "compressor_segment_pct": seg, "swap_used_gb": swap,
            "wired_projected_gb": 0.0, "disk_free_gb": 500.0}


class ChildCase(unittest.TestCase):
    """Provides an isolated config and disposable sleeping children."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        # No argument-substring protection: the interpreter path of the test
        # run must not decide whether the child counts as protected.
        self.cfg = GovernorConfig(state_dir=Path(self._tmp.name), protected_arg_substrings=(),
                                  resume_cooldown_sec=0.0)
        for module, limit in ((signals, "PS_TIMEOUT_SEC"), (state, "STATUS_PATIENCE_SEC"),
                              (state, "RECORD_PATIENCE_SEC")):
            patience = patch.object(module, limit, 900.0)  # a busy test machine is not the subject
            patience.start()
            self.addCleanup(patience.stop)

    def spawn(self):
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"],
                                 start_new_session=True)
        self.addCleanup(self._reap, child)
        self.assertTrue(wait_for(lambda: self.row(child.pid) is not None))
        return child

    @staticmethod
    def _reap(child):
        for sig in (signal.SIGCONT, signal.SIGKILL):
            try:
                os.killpg(child.pid, sig)
            except OSError:
                pass
        child.wait(timeout=90)

    @staticmethod
    def row(pid):
        for row in signals._process_rows():
            if row["pid"] == pid:
                return row
        return None

    def only(self, pid):
        """Patch discovery so that the given child is the only candidate."""
        def fake(cfg, exclude=(), include_stopped=False, paused=None):
            row = self.row(pid)
            if row is None or pid in set(exclude):
                return []
            if row["is_stopped"] and not include_stopped:
                return []
            return [{**row, "leased": False}]
        return patch(MOD + ".signals.find_batch_workers", side_effect=fake)


class LstartParsingTests(unittest.TestCase):
    def test_lstart_with_spaces_is_kept_whole(self):
        row = signals.parse_process_line(
            "  4242  4000  4242   501 S    1048576   00:01 Sun Dec 13 01:27:04 2026 /usr/bin/python3")
        self.assertEqual(row["start_time"], "Sun Dec 13 01:27:04 2026")
        self.assertEqual(row["comm"], "/usr/bin/python3")
        self.assertEqual((row["pid"], row["ppid"], row["pgid"], row["uid"]), (4242, 4000, 4242, 501))
        self.assertAlmostEqual(row["rss_gb"], 1.0)
        self.assertFalse(row["is_stopped"])

    def test_padded_day_of_month(self):
        row = signals.parse_process_line(
            "7 1 7 501 T 2048 01-02:03:04 Sun Dec  6 01:27:04 2026 worker")
        self.assertEqual(row["start_time"], "Sun Dec 6 01:27:04 2026")
        self.assertTrue(row["is_stopped"])

    def test_multi_word_command_name(self):
        row = signals.parse_process_line(
            "9 1 9 501 S 4096 10:00 Mon Jan  5 09:00:00 2026 /Apps/My Tool.app/Contents/MacOS/My Tool Helper (Renderer)")
        self.assertEqual(row["start_time"], "Mon Jan 5 09:00:00 2026")
        self.assertEqual(row["comm"], "/Apps/My Tool.app/Contents/MacOS/My Tool Helper (Renderer)")

    def test_short_or_garbled_rows_are_skipped(self):
        self.assertIsNone(signals.parse_process_line(""))
        self.assertIsNone(signals.parse_process_line("1 2 3 501 S 10 00:01 Sun Dec 13"))
        self.assertIsNone(signals.parse_process_line(
            "x 1 9 501 S 4096 10:00 Mon Jan 5 09:00:00 2026 cmd"))

    def test_snapshot_matches_ps_lstart_for_a_real_process(self):
        with patch.object(signals, "PS_TIMEOUT_SEC", 60.0):
            me = [r for r in signals._process_rows() if r["pid"] == os.getpid()]
        self.assertEqual(len(me), 1)
        raw = subprocess.run(["ps", "-p", str(os.getpid()), "-o", "lstart="],
                             stdout=subprocess.PIPE, env={**os.environ, "LC_ALL": "C", "TZ": "UTC0"},
                             check=False).stdout.decode()
        self.assertEqual(len(me[0]["start_time"].split()), signals.LSTART_TOKENS)
        self.assertEqual(me[0]["start_time"], " ".join(raw.split()))
        self.assertIs(signals.verified_lstart(os.getpid(), me[0]["start_time"]), True)

    def test_identity_normalises_whitespace(self):
        with patch(MOD + ".signals._ps", return_value=b"Sun Dec  6 01:27:04 2026\n"):
            self.assertIs(signals.verified_lstart(os.getpid(), "Sun Dec 6 01:27:04 2026"), True)
            self.assertIs(signals.verified_lstart(os.getpid(), "Sun Dec 6 01:27:05 2026"), False)

    def test_identity_of_dead_pid_is_false(self):
        child = subprocess.Popen([sys.executable, "-c", "pass"])
        child.wait()
        self.assertIs(signals.verified_lstart(child.pid, "Sun Dec 13 01:27:04 2026"), False)

    def test_truncated_record_from_0_1_0_still_matches_by_prefix(self):
        with patch(MOD + ".signals._ps", return_value=b"Sun Dec 13 01:27:04 2026\n"):
            self.assertIs(signals.verified_lstart(os.getpid(), "Sun"), True)
            self.assertIs(signals.verified_lstart(os.getpid(), "Mon"), False)

    def test_protected_check_handles_multi_word_command(self):
        cfg = GovernorConfig(state_dir=tempfile.mkdtemp(),
                             protected_basenames=frozenset({"my tool helper"}),
                             protected_arg_substrings=())
        with patch(MOD + ".signals._ps", side_effect=[b"/Apps/My Tool.app/My Tool Helper\n"]):
            self.assertTrue(signals.is_protected(5, cfg))
        with patch(MOD + ".signals._ps", side_effect=[b"/opt/other tool\n", b"/opt/other tool --x\n"]):
            self.assertFalse(signals.is_protected(5, cfg))


class PauseResumeRealProcessTests(ChildCase):
    def test_pause_then_resume_round_trip(self):
        child = self.spawn()
        paused = {}
        record = signals.pause_worker(self.row(child.pid), self.cfg, paused)
        self.assertIsNotNone(record)
        self.assertTrue(wait_for(lambda: is_stopped(child.pid)))
        self.assertEqual(len(record["start_time"].split()), 5)
        on_disk = load_paused_state(self.cfg)
        self.assertEqual(on_disk[child.pid]["start_time"], record["start_time"])
        self.assertTrue(record["group_stopped"])

        self.assertEqual(signals.resume_all_paused(self.cfg), 1)
        self.assertTrue(wait_for(lambda: not is_stopped(child.pid)))
        self.assertEqual(load_paused_state(self.cfg), {})
        self.assertIsNone(child.poll())

    def test_guard_apply_full_cycle_at_steady_85_percent(self):
        """Steady 85% (no climb) pauses on the third sample; relief resumes."""
        child = self.spawn()
        controller, paused = GuardController(), {}
        with self.only(child.pid):
            results = [signals.guard_step(self.cfg, metrics(seg=85.0), controller, paused, dry_run=False)
                       for _ in range(3)]
            self.assertNotIn("paused_pid", results[0])
            self.assertNotIn("paused_pid", results[1])
            self.assertEqual(results[2].get("paused_pid"), child.pid)
            self.assertTrue(wait_for(lambda: is_stopped(child.pid)))
            self.assertIn(child.pid, load_paused_state(self.cfg))

            # Still at 85%: stays paused, nothing else is paused, no resume.
            # Fixed clock: on a stalled machine real time could pass max_pause_sec.
            soon = paused[child.pid]["paused_at"] + 1
            hold = signals.guard_step(self.cfg, metrics(seg=85.0), controller, paused, dry_run=False, now=soon)
            self.assertEqual(hold["resumed"], 0)
            self.assertTrue(is_stopped(child.pid))

            relief = [signals.guard_step(self.cfg, metrics(seg=60.0), controller, paused, dry_run=False, now=soon)
                      for _ in range(3)]
        self.assertEqual(relief[0]["resumed"], 0)
        self.assertEqual(relief[1]["resumed"], 0)
        self.assertEqual(relief[2]["resumed_pids"], [child.pid])
        self.assertTrue(wait_for(lambda: not is_stopped(child.pid)))
        self.assertEqual(paused, {})
        self.assertEqual(load_paused_state(self.cfg), {})

    def test_dry_run_never_signals(self):
        child = self.spawn()
        controller, paused = GuardController(), {}
        with self.only(child.pid), patch("os.kill") as kill, patch("os.killpg") as killpg:
            results = [signals.guard_step(self.cfg, metrics(seg=85.0), controller, paused, dry_run=True)
                       for _ in range(3)]
            assert_no_signal_sent(self, kill, killpg)
        self.assertEqual(results[2].get("would_pause_pid"), child.pid)
        self.assertNotIn("paused_pid", results[2])
        self.assertFalse(is_stopped(child.pid))
        self.assertEqual(paused, {})

    def test_max_pause_sec_resumes_even_during_telemetry_blackout(self):
        child = self.spawn()
        paused = {}
        self.assertIsNotNone(signals.pause_worker(self.row(child.pid), self.cfg, paused))
        self.assertTrue(wait_for(lambda: is_stopped(child.pid)))
        controller = GuardController()
        early = signals.guard_step(self.cfg, metrics(valid=False), controller, paused, dry_run=False,
                                   now=paused[child.pid]["paused_at"] + self.cfg.max_pause_sec - 5)
        self.assertEqual(early["resumed"], 0)
        late = signals.guard_step(self.cfg, metrics(valid=False), controller, paused, dry_run=False,
                                  now=paused[child.pid]["paused_at"] + self.cfg.max_pause_sec + 5)
        self.assertEqual(late["resumed_pids"], [child.pid])
        self.assertTrue(wait_for(lambda: not is_stopped(child.pid)))

    def test_reused_pid_is_not_signalled_and_record_is_dropped(self):
        child = self.spawn()
        os.kill(child.pid, signal.SIGSTOP)
        self.assertTrue(wait_for(lambda: is_stopped(child.pid)))
        stale = {child.pid: {"pid": child.pid, "pgid": child.pid, "group_stopped": True,
                             "start_time": "Thu Jan 1 00:00:00 1970", "paused_at": time.time()}}
        save_paused_state(self.cfg, stale)
        self.assertEqual(signals.resume_all_paused(self.cfg), 0)
        self.assertTrue(is_stopped(child.pid))          # not ours: left alone
        self.assertEqual(load_paused_state(self.cfg), {})  # and not kept forever

    def test_dead_worker_record_is_dropped(self):
        child = subprocess.Popen([sys.executable, "-c", "pass"])
        child.wait()
        save_paused_state(self.cfg, {child.pid: {"pid": child.pid, "pgid": child.pid,
                                                 "start_time": "Sun Dec 13 01:27:04 2026",
                                                 "paused_at": time.time(), "group_stopped": True}})
        self.assertEqual(signals.resume_all_paused(self.cfg), 0)
        self.assertEqual(load_paused_state(self.cfg), {})

    def test_unknown_identity_keeps_record_unless_failing_open(self):
        child = self.spawn()
        paused = {}
        record = signals.pause_worker(self.row(child.pid), self.cfg, paused)
        self.assertTrue(wait_for(lambda: is_stopped(child.pid)))
        with patch(MOD + ".signals._ps", return_value=b""):
            self.assertEqual(signals.resume_one(child.pid, record, self.cfg), signals.RETRY)
            self.assertTrue(is_stopped(child.pid))
            self.assertEqual(signals.resume_one(child.pid, record, self.cfg, fail_open=True),
                             signals.RESUMED)
        self.assertTrue(wait_for(lambda: not is_stopped(child.pid)))

    def test_five_consecutive_guard_errors_fail_open(self):
        child = self.spawn()
        paused = {}
        self.assertIsNotNone(signals.pause_worker(self.row(child.pid), self.cfg, paused))
        self.assertTrue(wait_for(lambda: is_stopped(child.pid)))
        controller = GuardController()
        soon = paused[child.pid]["paused_at"] + 1  # fixed clock, as above
        with patch.object(GuardController, "step", side_effect=RuntimeError("boom")):
            for _ in range(4):
                out = signals.guard_step(self.cfg, metrics(seg=85.0), controller, paused, dry_run=False, now=soon)
                self.assertFalse(out["guard_degraded"])
            self.assertTrue(is_stopped(child.pid))
            out = signals.guard_step(self.cfg, metrics(seg=85.0), controller, paused, dry_run=False, now=soon)
        self.assertTrue(out["guard_degraded"])
        self.assertEqual(out["resumed"], 1)
        self.assertTrue(wait_for(lambda: not is_stopped(child.pid)))


class KillPathTests(ChildCase):
    def test_red_streak_terminates_paused_worker_and_clears_its_record(self):
        child = self.spawn()
        paused = {}
        self.assertIsNotNone(signals.pause_worker(self.row(child.pid), self.cfg, paused))
        self.assertTrue(wait_for(lambda: is_stopped(child.pid)))
        controller = GuardController()
        with self.only(child.pid):
            out = [signals.guard_step(self.cfg, metrics(seg=91.0), controller, paused, dry_run=False)
                   for _ in range(3)]
        self.assertNotIn("killed_pid", out[1])
        self.assertEqual(out[2].get("killed_pid"), child.pid)
        self.assertEqual(child.wait(timeout=90), -signal.SIGTERM)
        self.assertEqual(paused, {})
        self.assertEqual(load_paused_state(self.cfg), {})

    def test_dry_run_red_reports_but_does_not_kill(self):
        child = self.spawn()
        controller = GuardController()
        with self.only(child.pid):
            out = [signals.guard_step(self.cfg, metrics(seg=91.0), controller, {}, dry_run=True)
                   for _ in range(3)]
        self.assertEqual(out[2].get("would_kill_pid"), child.pid)
        self.assertIsNone(child.poll())

    def test_protected_worker_is_never_paused_or_killed(self):
        child = self.spawn()
        cfg = GovernorConfig(state_dir=self.cfg.state_dir, protected_arg_substrings=("time.sleep(300)",))
        self.assertIsNone(signals.pause_worker(self.row(child.pid), cfg, {}))
        self.assertFalse(signals.terminate_worker(self.row(child.pid), cfg))
        self.assertFalse(is_stopped(child.pid))
        self.assertIsNone(child.poll())


class WriteAheadTests(ChildCase):
    def test_no_signal_when_state_cannot_be_written(self):
        child = self.spawn()
        paused = {}
        with patch(MOD + ".signals.save_paused_state", return_value=False), \
                patch("os.kill") as kill, patch("os.killpg") as killpg:
            self.assertIsNone(signals.pause_worker(self.row(child.pid), self.cfg, paused))
            assert_no_signal_sent(self, kill, killpg)
        self.assertEqual(paused, {})
        self.assertFalse(is_stopped(child.pid))

    def test_record_is_on_disk_before_sigstop_is_sent(self):
        child = self.spawn()
        row = self.row(child.pid)
        seen = {}

        def fake_killpg(pgid, signum):
            seen["signal"] = signum
            seen["on_disk"] = json.loads(self.cfg.path("paused_state.json").read_text())

        with patch("os.killpg", side_effect=fake_killpg):
            record = signals.pause_worker(row, self.cfg, {})
        self.assertEqual(seen["signal"], signal.SIGSTOP)
        self.assertEqual(seen["on_disk"][str(child.pid)]["start_time"], row["start_time"])
        self.assertEqual(seen["on_disk"][str(child.pid)]["pgid"], record["pgid"])

    def test_failed_signal_rolls_the_record_back(self):
        child = self.spawn()
        paused = {}
        with patch("os.killpg", side_effect=PermissionError()):
            self.assertIsNone(signals.pause_worker(self.row(child.pid), self.cfg, paused))
        self.assertEqual(paused, {})
        self.assertEqual(load_paused_state(self.cfg), {})

    def test_stale_snapshot_identity_is_refused(self):
        child = self.spawn()
        row = dict(self.row(child.pid), start_time="Thu Jan 1 00:00:00 1970")
        with patch("os.kill") as kill, patch("os.killpg") as killpg:
            self.assertIsNone(signals.pause_worker(row, self.cfg, {}))
            assert_no_signal_sent(self, kill, killpg)


class AtomicWriteTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)

    def test_replaces_content_and_leaves_no_temp_files(self):
        path = self.dir / "s.json"
        self.assertTrue(atomic_write_json(path, {"a": 1}))
        self.assertTrue(atomic_write_json(path, {"a": 2}))
        self.assertEqual(json.loads(path.read_text()), {"a": 2})
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), ["s.json", "s.json.lock"])

    def test_failed_write_keeps_previous_file_intact(self):
        path = self.dir / "s.json"
        atomic_write_json(path, {"a": 1})
        self.assertFalse(atomic_write_json(path, {"a": object()}))
        self.assertFalse(atomic_write_json(path, {"a": float("nan")}))
        with patch("os.replace", side_effect=OSError("disk full")):
            self.assertFalse(atomic_write_json(path, {"a": 3}))
        self.assertEqual(json.loads(path.read_text()), {"a": 1})
        self.assertEqual([p.name for p in self.dir.iterdir() if p.name.endswith(".tmp")], [])

    def test_stale_lock_file_from_a_crashed_writer_does_not_block(self):
        path = self.dir / "s.json"
        (self.dir / "s.json.lock").write_text("")   # 0.1.0-style leftover lock
        self.assertTrue(atomic_write_json(path, {"a": 1}, lock_timeout=0.0))  # no waiting at all

    def test_lock_held_by_another_writer_times_out_without_writing(self):
        import fcntl
        path = self.dir / "s.json"
        atomic_write_json(path, {"a": 1})
        holder = os.open(self.dir / "s.json.lock", os.O_CREAT | os.O_RDWR)
        self.addCleanup(os.close, holder)
        fcntl.flock(holder, fcntl.LOCK_EX)
        self.assertFalse(atomic_write_json(path, {"a": 2}, lock_timeout=0.2))
        self.assertEqual(json.loads(path.read_text()), {"a": 1})
        fcntl.flock(holder, fcntl.LOCK_UN)
        self.assertTrue(atomic_write_json(path, {"a": 2}, lock_timeout=0.2))

    def test_corrupt_pause_state_is_quarantined_not_deleted(self):
        cfg = GovernorConfig(state_dir=self.dir)
        cfg.path("paused_state.json").write_text("{not json")
        self.assertEqual(load_paused_state(cfg), {})
        self.assertFalse(cfg.path("paused_state.json").exists())
        self.assertEqual(len(list(self.dir.glob("paused_state.json.corrupt-*"))), 1)

    def test_pause_state_that_cannot_be_opened_is_an_error_and_stays_in_place(self):
        """Being out of file descriptors does not mean that nothing is paused."""
        cfg = GovernorConfig(state_dir=self.dir)
        save_paused_state(cfg, {7: {"pid": 7, "start_time": "Sun Dec 13 01:27:04 2026"}})
        with patch.object(Path, "read_text", side_effect=OSError(errno.ENFILE, "file table overflow")):
            with self.assertRaises(OSError):
                load_paused_state(cfg)
        self.assertEqual(list(load_paused_state(cfg)), [7])


class PolicyDebounceTests(unittest.TestCase):
    def setUp(self):
        self.cfg = GovernorConfig(physical_memory_gb=128, state_dir=tempfile.mkdtemp())

    def test_first_pause_needs_no_climb(self):
        c = GuardController()
        out = [c.step(metrics(seg=85.0), self.cfg, now=100 + i, paused_count=0)["pause"]
               for i in range(3)]
        self.assertEqual(out, [False, False, True])

    def test_steady_swap_pressure_also_pauses(self):
        c = GuardController()
        out = [c.step(metrics(swap=63.0), self.cfg, now=100 + i, paused_count=0)["pause"]
               for i in range(3)]
        self.assertEqual(out, [False, False, True])

    def test_second_pause_needs_cooldown_and_climb(self):
        c = GuardController()
        for i in range(3):
            c.step(metrics(seg=85.0), self.cfg, now=100 + i, paused_count=0)
        c.note_pause(now=102, seg=85.0, swap=0.0)
        # Same pressure, long after the cooldown: no cascade.
        self.assertFalse(c.step(metrics(seg=85.0), self.cfg, now=200, paused_count=1)["pause"])
        # Climbed, but inside the cooldown: no cascade yet.
        c.note_pause(now=200, seg=85.0, swap=0.0)
        self.assertFalse(c.step(metrics(seg=87.0), self.cfg, now=205, paused_count=1)["pause"])
        # Climbed and cooled down: pause the next worker.
        self.assertTrue(c.step(metrics(seg=87.0), self.cfg, now=211, paused_count=1)["pause"])

    def test_interrupted_streak_restarts_debounce(self):
        c = GuardController()
        seq = [85.0, 85.0, 60.0, 85.0, 85.0, 85.0]
        out = [c.step(metrics(seg=s), self.cfg, now=100 + i, paused_count=0)["pause"]
               for i, s in enumerate(seq)]
        self.assertEqual(out, [False, False, False, False, False, True])

    def test_blackout_clears_streaks_and_takes_no_action(self):
        c = GuardController()
        c.step(metrics(seg=85.0), self.cfg, now=100)
        c.step(metrics(seg=85.0), self.cfg, now=101)
        out = c.step(metrics(valid=False), self.cfg, now=102)
        self.assertEqual((out["zone"], out["pause"], out["kill"], out["resume"]),
                         ("BLACKOUT", False, False, False))
        self.assertFalse(c.step(metrics(seg=85.0), self.cfg, now=103)["pause"])

    def test_resume_needs_three_low_samples_and_a_paused_worker(self):
        c = GuardController()
        out = [c.step(metrics(seg=60.0), self.cfg, now=100 + i, paused_count=1)["resume"]
               for i in range(3)]
        self.assertEqual(out, [False, False, True])
        self.assertFalse(c.step(metrics(seg=60.0), self.cfg, now=110, paused_count=0)["resume"])


class GuardLoopTests(ChildCase):
    def test_default_iterations_runs_until_stopped(self):
        self.assertEqual(cli_parse(["guard"]).iterations, 0)
        calls = {"n": 0}

        def step(*_a, **_k):
            calls["n"] += 1
            if calls["n"] >= 5:
                raise KeyboardInterrupt
            return {}

        with patch(MOD + ".cli.read_vm_telemetry", return_value=metrics()), \
                patch(MOD + ".cli.guard_step", side_effect=step), \
                patch(MOD + ".cli.time.sleep"), patch("builtins.print"):
            with self.assertRaises(KeyboardInterrupt):
                cli.run_guard(self.cfg, apply=False, interval=0.0, iterations=0)
        self.assertEqual(calls["n"], 5)

    def test_apply_and_dry_run_are_mutually_exclusive(self):
        with self.assertRaises(SystemExit), patch("sys.stderr"):
            cli.main(["guard", "--apply", "--dry-run"])

    def test_bounded_apply_run_pauses_then_releases_on_return(self):
        child = self.spawn()
        seen = []

        def spy(*a, **k):
            out = signals.guard_step(*a, **k)
            seen.append((out.get("paused_pid"), is_stopped(child.pid)))
            return out

        with self.only(child.pid), patch("signal.signal"), patch("builtins.print"), \
                patch(MOD + ".cli.read_vm_telemetry", side_effect=lambda *a, **k: metrics(seg=85.0)), \
                patch(MOD + ".cli.guard_step", side_effect=spy):
            self.assertEqual(cli.run_guard(self.cfg, apply=True, interval=0.05, iterations=4), 0)
        self.assertEqual([s[0] for s in seen], [None, None, child.pid, None])
        self.assertTrue(seen[3][1])                       # was really stopped mid-run
        self.assertTrue(wait_for(lambda: not is_stopped(child.pid)))
        self.assertEqual(load_paused_state(self.cfg), {})

    def test_startup_reconciles_workers_left_by_a_dead_guard(self):
        child = self.spawn()
        self.assertIsNotNone(signals.pause_worker(self.row(child.pid), self.cfg, {}))
        self.assertTrue(wait_for(lambda: is_stopped(child.pid)))
        on_disk = []

        def telemetry(*_a, **_k):
            on_disk.append(load_paused_state(self.cfg))
            return metrics()

        with patch("signal.signal"), patch("builtins.print"), \
                patch(MOD + ".cli.read_vm_telemetry", side_effect=telemetry), \
                patch(MOD + ".signals.find_batch_workers", return_value=[]):
            cli.run_guard(self.cfg, apply=True, interval=0.05, iterations=2)
        self.assertTrue(wait_for(lambda: not is_stopped(child.pid)))
        self.assertEqual(on_disk[1], {})
        self.assertEqual(load_paused_state(self.cfg), {})


def cli_parse(argv):
    """Parse guard arguments without running the loop."""
    captured = {}

    def fake(cfg, apply=False, interval=1.5, iterations=0):
        captured.update(apply=apply, interval=interval, iterations=iterations)
        return 0

    with patch(MOD + ".cli.run_guard", side_effect=fake):
        cli.main(argv)
    return type("Args", (), captured)


DRIVER = r"""
import os
import sys
import time
from pathlib import Path
from unittest.mock import patch
from apple_silicon_memory_governor import cli, signals
from apple_silicon_memory_governor.config import GovernorConfig

signals.PS_TIMEOUT_SEC = 60.0
target, state_dir, stalled = int(sys.argv[1]), sys.argv[2], "stalled" in sys.argv
rename = os.replace
cfg = GovernorConfig(state_dir=Path(state_dir), protected_arg_substrings=())

def only(cfg, exclude=(), include_stopped=False, paused=None):
    rows = [r for r in signals._process_rows() if r["pid"] == target]
    if not rows or target in set(exclude) or (rows[0]["is_stopped"] and not include_stopped):
        return []
    return [dict(rows[0], leased=False)]

def hot(*_a, **_k):
    return {"telemetry_valid": True, "compressor_segment_pct": 85.0, "swap_used_gb": 0.0,
            "wired_projected_gb": 0.0, "disk_free_gb": 500.0}

def replace(source, target):
    if stalled and str(target).endswith("live_memory.json") and cfg.path("paused_state.json").exists():
        time.sleep(3600)
    rename(source, target)

with patch("apple_silicon_memory_governor.signals.find_batch_workers", side_effect=only), \
        patch("apple_silicon_memory_governor.cli.read_vm_telemetry", side_effect=hot), \
        patch("os.replace", side_effect=replace):
    raise SystemExit(cli.run_guard(cfg, apply=True, interval=0.05, iterations=0))
"""


class SignalExitRecoveryTests(ChildCase):
    """A real guard process that is signalled must release what it paused."""

    def _run(self, signum, *options):
        child = self.spawn()
        guard = subprocess.Popen(
            [sys.executable, "-c", DRIVER, str(child.pid), str(self.cfg.state_dir), *options],
            env={**os.environ, "PYTHONPATH": SRC}, stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE)
        try:  # the limits are long because a rename can take minutes on a busy disk
            paused = wait_for(lambda: is_stopped(child.pid) or guard.poll() is not None, timeout=900)
            if guard.poll() is not None:
                self.fail("guard exited early: " + guard.stderr.read().decode("utf-8", "replace"))
            self.assertTrue(paused)
            self.assertIn(child.pid, load_paused_state(self.cfg))
            guard.send_signal(signum)
            code = guard.wait(timeout=900)
        finally:
            if guard.poll() is None:
                guard.kill()
                guard.wait()
            guard.stderr.close()
        self.assertEqual(code, 128 + signum)
        self.assertTrue(wait_for(lambda: not is_stopped(child.pid)))
        self.assertIsNone(child.poll())
        self.assertEqual(load_paused_state(self.cfg), {})

    def test_sigterm(self):
        self._run(signal.SIGTERM)

    def test_sigint(self):
        self._run(signal.SIGINT)

    def test_sighup(self):
        self._run(signal.SIGHUP)

    def test_sigquit(self):
        self._run(signal.SIGQUIT)

    def test_sigterm_while_the_disk_stalls(self):
        self._run(signal.SIGTERM, "stalled")


if __name__ == "__main__":
    unittest.main()
