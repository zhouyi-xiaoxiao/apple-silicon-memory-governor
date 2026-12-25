"""Never signal a stranger, never leave a stopped process behind.

Every signal in this file goes to processes the test started itself.
"""
import copy
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from apple_silicon_memory_governor import cli, signals, state
from apple_silicon_memory_governor.config import GovernorConfig
from apple_silicon_memory_governor.policy import GuardController
from apple_silicon_memory_governor.state import atomic_write_json, load_paused_state

MOD = "apple_silicon_memory_governor"
SRC = str(Path(__file__).resolve().parents[1] / "src")
OTHER_TIME = "Thu Jan 1 00:00:00 1970"
ORANGE = {"telemetry_valid": True, "compressor_segment_pct": 85.0, "swap_used_gb": 0.0}

# A leader that starts one child in its own group, prints its PID and sleeps.
FAMILY = ("import subprocess, sys, time; "
          "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(300)']); "
          "print(child.pid, flush=True); time.sleep(300)")


def wait_for(predicate, timeout=90.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()


def made_up_row(pid, pgid, rss, state="S"):
    return {"pid": pid, "ppid": 1, "pgid": pgid, "uid": os.getuid(), "state": state,
            "is_stopped": state == "T", "rss_gb": rss, "elapsed": "01:00",
            "start_time": f"Mon Jan 5 09:00:{pid % 60:02d} 2026", "comm": "x"}


def state_of(pid):
    out = subprocess.run(["ps", "-p", str(pid), "-o", "state="], stdout=subprocess.PIPE,
                         stderr=subprocess.DEVNULL, check=False).stdout
    return out.decode().strip()


class SafetyCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.cfg = GovernorConfig(physical_memory_gb=16, state_dir=Path(self._tmp.name),
                                  protected_arg_substrings=(), term_grace_sec=0.3)
        for module, limit in ((signals, "PS_TIMEOUT_SEC"), (state, "STATUS_PATIENCE_SEC"),
                              (state, "RECORD_PATIENCE_SEC")):
            patience = patch.object(module, limit, 900.0)  # a busy test machine is not the subject
            patience.start()
            self.addCleanup(patience.stop)

    def spawn(self, code="import time; time.sleep(300)", **kwargs):
        child = subprocess.Popen([sys.executable, "-c", code], start_new_session=True, **kwargs)
        self.addCleanup(self._reap, child)
        self.assertTrue(wait_for(lambda: self.row(child.pid) is not None))
        return child

    @staticmethod
    def _reap(child):
        for signum in (signal.SIGCONT, signal.SIGKILL):
            try:
                os.killpg(child.pid, signum)
            except OSError:
                pass
        child.wait(timeout=90)
        if child.stdout:
            child.stdout.close()

    @staticmethod
    def row(pid):
        return next((row for row in signals._process_rows() if row["pid"] == pid), None)


class TerminateIdentityTests(SafetyCase):
    def test_a_reused_pid_is_not_terminated(self):
        child = self.spawn()
        stale = dict(self.row(child.pid), start_time=OTHER_TIME)
        self.assertFalse(signals.terminate_worker(stale, self.cfg))
        self.assertFalse(signals.terminate_worker(dict(stale, start_time=""), self.cfg))
        time.sleep(0.2)
        self.assertIsNone(child.poll())

    def test_sigkill_is_withheld_when_the_pid_changed_hands_during_the_grace_period(self):
        child = self.spawn("import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                           "print('ready', flush=True); time.sleep(300)", stdout=subprocess.PIPE)
        self.assertEqual(child.stdout.readline(), b"ready\n")
        row = self.row(child.pid)
        for later in (False, None):
            with patch(MOD + ".signals.verified_lstart", side_effect=[True, later]), \
                    patch(MOD + ".signals._has_exited", return_value=False):
                self.assertTrue(signals.terminate_worker(row, self.cfg))  # it did get SIGTERM
            self.assertIsNone(child.poll())
        self.assertTrue(signals.terminate_worker(row, self.cfg))  # unchanged identity: escalates
        self.assertEqual(child.wait(timeout=90), -signal.SIGKILL)


class KillOrderTests(SafetyCase):
    def would_kill(self, rows, paused, now=1_000_000.0):
        """The choice of a dry run in a kill zone that has lasted three samples."""
        controller = GuardController()
        red = {"telemetry_valid": True, "compressor_segment_pct": 91.0, "swap_used_gb": 0.0}
        with patch(MOD + ".signals._process_rows", return_value=rows), \
                patch(MOD + ".signals.is_protected", return_value=False):
            steps = [signals.guard_step(self.cfg, red, controller, paused, dry_run=True, now=now)
                     for _ in range(3)]
        return steps[2].get("would_kill_pid")

    def test_a_worker_that_was_stopped_for_too_long_goes_first(self):
        """Its resident size says little: what a stopped process holds is soon compressed or swapped out."""
        stopped, busy = made_up_row(900001, 900001, 0.2, state="T"), made_up_row(900002, 900002, 9.0)
        record = {"pid": stopped["pid"], "pgid": stopped["pgid"], "start_time": stopped["start_time"],
                  "group_stopped": True}
        late, recent = 1_000_000.0 - self.cfg.max_pause_sec - 1, 1_000_000.0 - 5
        self.assertEqual(self.would_kill([busy, stopped], {900001: dict(record, paused_at=late)}), 900001)
        self.assertEqual(self.would_kill([busy, stopped], {900001: dict(record, paused_at=recent)}), 900002)
        self.assertEqual(self.would_kill([stopped], {900001: dict(record, paused_at=recent)}), 900001)

    def test_a_paused_worker_counts_with_the_size_it_had_when_it_was_paused(self):
        """It shrinks during ``swap_kill_delay_sec``, and a smaller bystander must not take its place."""
        hog = self.spawn()
        paused = {}
        signals.pause_worker(dict(self.row(hog.pid), rss_gb=6.0), self.cfg, paused)
        self.assertEqual(load_paused_state(self.cfg)[hog.pid]["rss_gb"], 6.0)
        paused[hog.pid]["paused_at"] = 1_000_000.0 - 20
        shrunk = dict(self.row(hog.pid), rss_gb=0.1)
        for bystander_gb, expected in ((3.0, hog.pid), (9.0, 900002)):
            rows = [made_up_row(900002, 900002, bystander_gb), shrunk]
            self.assertEqual(self.would_kill(rows, copy.deepcopy(paused)), expected)

    def test_a_stranger_does_not_inherit_the_place_of_a_dead_worker(self):
        """The worker is gone and its number was given to another process."""
        busy = made_up_row(900002, 900002, 9.0)
        for size in (0.2, 5.0):  # too small to be a worker at all, and large enough
            stranger = made_up_row(900001, 900001, size)
            record = {"pid": 900001, "pgid": 900001, "start_time": OTHER_TIME, "paused_at": 1.0,
                      "group_stopped": False}
            self.assertEqual(self.would_kill([stranger, busy], {900001: dict(record)}), 900002)
            self.assertEqual(self.would_kill([stranger], {900001: dict(record)}),
                             900001 if size >= self.cfg.min_worker_rss_gb else None)

    def test_the_kill_cooldown_holds_when_ps_cannot_tell_whether_the_worker_has_gone(self):
        """Or the next process would be terminated before the first has given back its memory."""
        child = self.spawn("import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                           "print('ready', flush=True); time.sleep(300)", stdout=subprocess.PIPE)
        self.assertEqual(child.stdout.readline(), b"ready\n")
        row, controller = self.row(child.pid), GuardController(red_streak=2, seg_red_streak=2)
        sample = {"telemetry_valid": True, "compressor_segment_pct": 91.0, "swap_used_gb": 0.0}
        with patch(MOD + ".signals.find_batch_workers", return_value=[row]), \
                patch(MOD + ".signals.verified_lstart", side_effect=[True, None]), \
                patch(MOD + ".signals._has_exited", return_value=False):
            first, second = (signals.guard_step(self.cfg, sample, controller, {}, dry_run=False) for _ in range(2))
        self.assertEqual(first.get("killed_pid"), child.pid)
        self.assertFalse(second["kill"])
        self.assertIsNone(child.poll())


class StrandedGroupTests(SafetyCase):
    def test_children_are_resumed_when_their_stopped_leader_was_killed(self):
        leader = self.spawn(FAMILY, stdout=subprocess.PIPE)
        child_pid = int(leader.stdout.readline())
        record = signals.pause_worker(self.row(leader.pid), self.cfg, {})
        self.assertTrue(record["group_stopped"])
        self.assertTrue(wait_for(lambda: state_of(child_pid).startswith("T")))
        os.kill(leader.pid, signal.SIGKILL)  # someone else kills only the leader
        leader.wait(timeout=90)
        self.assertTrue(state_of(child_pid).startswith("T"))  # nobody else wakes the child

        self.assertEqual(signals.resume_all_paused(self.cfg), 1)
        self.assertTrue(wait_for(lambda: not state_of(child_pid).startswith("T")))
        self.assertEqual(load_paused_state(self.cfg), {})

    def test_the_rest_of_the_group_wakes_up_when_only_its_worker_is_terminated(self):
        """Paused as a group, but at kill time ps was too slow to confirm the group."""
        leader = self.spawn(FAMILY, stdout=subprocess.PIPE)
        child_pid, paused = int(leader.stdout.readline()), {}
        self.assertTrue(signals.pause_worker(self.row(leader.pid), self.cfg, paused)["group_stopped"])
        self.assertTrue(wait_for(lambda: state_of(child_pid).startswith("T")))
        controller = GuardController()
        red = {"telemetry_valid": True, "compressor_segment_pct": 91.0, "swap_used_gb": 0.0}
        with patch(MOD + ".signals.find_batch_workers", side_effect=lambda *a, **k: [self.row(leader.pid)]), \
                patch(MOD + ".signals.is_safe_group", return_value=False):
            steps = [signals.guard_step(self.cfg, red, controller, paused, dry_run=False) for _ in range(3)]
        self.assertEqual(steps[2].get("killed_pid"), leader.pid)
        self.assertTrue(wait_for(lambda: not state_of(child_pid).startswith("T"), timeout=10.0))
        self.assertEqual((paused, load_paused_state(self.cfg)), ({}, {}))

    def test_a_group_wakes_up_although_the_pid_of_its_worker_was_reused(self):
        """The worker was not the group leader, so its number says nothing about the group."""
        leader = self.spawn(FAMILY, stdout=subprocess.PIPE)
        child_pid = int(leader.stdout.readline())
        paused = {}
        self.assertIsNotNone(signals.pause_worker(self.row(child_pid), self.cfg, paused))
        self.assertTrue(wait_for(lambda: state_of(leader.pid).startswith("T")))
        paused[child_pid]["start_time"] = OTHER_TIME  # looks like a stranger now
        self.assertEqual(signals.resume_all_paused(self.cfg, paused), 1)
        self.assertTrue(wait_for(lambda: not state_of(leader.pid).startswith("T"), timeout=10.0))

    def test_an_empty_group_is_simply_forgotten(self):
        child = self.spawn()
        signals.pause_worker(self.row(child.pid), self.cfg, {})
        os.kill(child.pid, signal.SIGKILL)
        child.wait(timeout=90)
        self.assertEqual(signals.resume_all_paused(self.cfg), 0)
        self.assertEqual(load_paused_state(self.cfg), {})


class TimeLimitTests(SafetyCase):
    """No pause outlasts max_pause_sec, whatever else has stopped working."""

    def step_at(self, child, paused, now):
        return signals.guard_step(self.cfg, {"telemetry_valid": False}, GuardController(), paused,
                                  dry_run=False, now=now)

    def paused_child(self):
        child, paused = self.spawn(), {}
        self.assertIsNotNone(signals.pause_worker(self.row(child.pid), self.cfg, paused))
        self.assertTrue(wait_for(lambda: state_of(child.pid).startswith("T")))
        return child, paused

    def test_when_ps_does_not_answer(self):
        child, paused = self.paused_child()
        start = paused[child.pid]["paused_at"]
        with patch(MOD + ".signals._ps", return_value=b""):
            self.assertEqual(self.step_at(child, paused, start + 1)["resumed_pids"], [])
            late = self.step_at(child, paused, start + self.cfg.max_pause_sec + 1)
        self.assertEqual(late["resumed_pids"], [child.pid])
        self.assertTrue(wait_for(lambda: not state_of(child.pid).startswith("T"), timeout=10.0))
        self.assertEqual(load_paused_state(self.cfg), {})

    def test_when_the_clock_was_set_back(self):
        child, paused = self.paused_child()
        step = self.step_at(child, paused, paused[child.pid]["paused_at"] - 3600)
        self.assertEqual(step["resumed_pids"], [child.pid])
        self.assertTrue(wait_for(lambda: not state_of(child.pid).startswith("T"), timeout=10.0))

    def test_when_nobody_reads_the_output(self):
        """`asmg guard | less`: once the pipe is full, a guard that waits in print() resumes nobody."""
        reader, writer = os.pipe()
        self.addCleanup(os.close, reader)
        os.set_blocking(writer, False)
        try:
            while True:
                os.write(writer, b"x" * 512)
        except BlockingIOError:
            os.set_blocking(writer, True)
        guard = subprocess.Popen(  # a dry run: the loop is the same, and it sends no signals
            [sys.executable, "-m", MOD + ".cli", "guard", "--iterations", "2", "--interval", "0.05",
             "--state-dir", self._tmp.name], env={**os.environ, "PYTHONPATH": SRC}, stdout=writer)
        os.close(writer)
        try:
            self.assertEqual(guard.wait(timeout=900), 0)  # it ends once the disk lets go of it
        finally:
            guard.kill()
            guard.wait()


class StalledDiskTests(SafetyCase):
    """On an overloaded Mac one rename took 343 s, while ps answered and files could be read."""

    def setUp(self):
        super().setUp()
        self.disk_works, self.waited_for = threading.Event(), []
        self.disk_works.set()
        self.threads, rename = set(threading.enumerate()), os.replace

        def replace(source, target):
            if threading.current_thread() is not threading.main_thread():
                self.disk_works.wait(120.0)
            elif not self.disk_works.is_set():
                self.waited_for.append(Path(target).name)  # here a guard would hang
            rename(source, target)

        stall = patch("os.replace", side_effect=replace)
        stall.start()
        self.addCleanup(stall.stop)
        self.addCleanup(self.disk_recovers)

    def disk_recovers(self):
        self.disk_works.set()
        for thread in set(threading.enumerate()) - self.threads:
            thread.join(900.0)

    def test_a_guard_goes_on_but_pauses_nobody_until_the_disk_is_back(self):
        class Paused(Exception):
            pass

        left_over, worker = self.spawn(), self.spawn()
        signals.pause_worker(self.row(left_over.pid), self.cfg, {})  # by a guard that was killed
        self.assertTrue(wait_for(lambda: state_of(left_over.pid).startswith("T")))
        row, reports = self.row(worker.pid), []

        def report(step):
            reports.append(step)
            self.assertEqual(self.waited_for, [])
            if len(reports) == 2:
                self.assertTrue(wait_for(lambda: not state_of(left_over.pid).startswith("T")))
            if len(reports) <= 7:
                self.assertFalse(state_of(worker.pid).startswith("T"))
            if len(reports) == 7:
                state.RECORD_PATIENCE_SEC = 900.0
                self.disk_works.set()
            if "paused_pid" in step:
                raise Paused

        self.disk_works.clear()
        with patch("signal.signal"), patch(MOD + ".cli._report", side_effect=report), \
                patch(MOD + ".cli.read_vm_telemetry", side_effect=lambda *_args, **_kwargs: dict(ORANGE)), \
                patch(MOD + ".signals.find_batch_workers", return_value=[row]), \
                patch.object(state, "STATUS_PATIENCE_SEC", 0.1), \
                patch.object(state, "RECORD_PATIENCE_SEC", 0.5), self.assertRaises(Paused):
            cli.run_guard(self.cfg, apply=True, interval=0.05)
        self.assertEqual(reports[0], {"startup_reconcile_resumed": 1})
        self.assertTrue(all(step["pause"] for step in reports[3:7]))  # it would have paused
        self.assertTrue(all(step["disk_stalled"] for step in reports[2:7]))
        self.assertEqual(reports[-1]["paused_pid"], worker.pid)
        self.assertTrue(wait_for(lambda: not state_of(worker.pid).startswith("T")))
        self.assertEqual(load_paused_state(self.cfg), {})

    def test_a_late_record_never_replaces_a_newer_one(self):
        files, first, second = state.GuardFiles(self.cfg), {1: {"pid": 1}}, {2: {"pid": 2}}
        self.disk_works.clear()
        with patch.object(state, "RECORD_PATIENCE_SEC", 0.1):
            self.assertFalse(files.save_paused(first))
            first.clear()  # the write still has the records it was given
            self.assertFalse(files.save_paused(second))
        self.assertEqual(len(set(threading.enumerate()) - self.threads), 1)  # the second did not start
        self.disk_recovers()
        self.assertEqual(list(load_paused_state(self.cfg)), [1])
        self.assertTrue(files.save_paused(second))
        self.assertEqual(list(load_paused_state(self.cfg)), [2])

    def test_every_sample_of_a_short_run_is_on_disk_when_it_ends(self):
        with patch(MOD + ".cli.guard_step", return_value={}), patch("builtins.print"), \
                patch(MOD + ".cli.read_vm_telemetry", side_effect=lambda *_args, **_kwargs: dict(ORANGE)):
            cli.run_guard(self.cfg, interval=0.0, iterations=3)
        live = json.loads(self.cfg.path("live_memory.json").read_text(encoding="utf-8"))
        rows = self.cfg.path("telemetry-history.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual((live["sample_seq"], len(rows)), (3, 3))

    def test_everybody_is_awake_before_the_record_file_is_written(self):
        workers = {pid: {"pid": pid, "paused_at": float(pid)} for pid in (1, 2, 3)}
        in_time, too_late, events = 4.0, 1000.0, []

        def step(now, controller):
            signals.guard_step(self.cfg, {"telemetry_valid": False}, controller, dict(workers), dry_run=False, now=now)

        with patch(MOD + ".signals.resume_one", side_effect=lambda pid, *_args, **_kwargs: events.append(pid)), \
                patch(MOD + ".signals.save_paused_state", side_effect=lambda _cfg, left: events.append(left) or True):
            signals.resume_all_paused(self.cfg, dict(workers))
            step(too_late, GuardController())
            with patch.object(GuardController, "step", side_effect=RuntimeError):
                step(too_late, GuardController())
                step(in_time, GuardController(errors=4))  # the fifth in a row
        self.assertEqual(events, [1, 2, 3, {}] * 4)


class TimeZoneTests(SafetyCase):
    """Start times are compared as text. The zone may differ: a laptop that travels, a shell with TZ set."""

    @staticmethod
    def zone(name):
        return patch.dict(os.environ, {"TZ": name})

    def test_a_worker_is_resumed_after_the_time_zone_changed(self):
        child = self.spawn()
        with self.zone("AAA-3"):
            signals.pause_worker(self.row(child.pid), self.cfg, {})
        self.assertTrue(wait_for(lambda: state_of(child.pid).startswith("T")))
        with self.zone("BBB+5"):
            self.assertEqual(signals.resume_all_paused(self.cfg), 1)
        self.assertTrue(wait_for(lambda: not state_of(child.pid).startswith("T"), timeout=10.0))

    def test_a_lease_is_recognised_from_another_time_zone(self):
        child = self.spawn()
        with self.zone("AAA-3"):
            lease = {"pid": child.pid, "need_gb": 3.0, "role": "running",
                     "start_time": signals.start_time_for_record(child.pid)}
        atomic_write_json(self.cfg.path("lease-1.json"), lease)
        with self.zone("BBB+5"):
            self.assertIn(child.pid, [row["pid"] for row in signals.find_batch_workers(self.cfg) if row["leased"]])

    def test_a_record_in_local_time_from_0_1_1_is_still_resumed(self):
        child = self.spawn()
        paused = {}
        signals.pause_worker(self.row(child.pid), self.cfg, paused)
        self.assertTrue(wait_for(lambda: state_of(child.pid).startswith("T")))
        with self.zone("AAA-3"):
            paused[child.pid]["start_time"] = subprocess.run(
                ["ps", "-p", str(child.pid), "-o", "lstart="], stdout=subprocess.PIPE,
                env={**os.environ, "LC_ALL": "C"}, check=True).stdout.decode()
            self.assertEqual(signals.resume_all_paused(self.cfg, paused), 1)
        self.assertTrue(wait_for(lambda: not state_of(child.pid).startswith("T"), timeout=10.0))


class ProtectionTests(SafetyCase):
    def test_a_process_whose_arguments_are_unknown_counts_as_protected(self):
        cfg = GovernorConfig(physical_memory_gb=16, state_dir=self.cfg.state_dir,
                             protected_arg_substrings=("keep-me",))
        with patch(MOD + ".signals._ps", side_effect=[b"/opt/bin/python3\n", b""]):
            self.assertTrue(signals.is_protected(5, cfg))
        with patch(MOD + ".signals._ps", side_effect=[b"/opt/bin/python3\n", b"python3 train.py\n"]):
            self.assertFalse(signals.is_protected(5, cfg))
        # Nothing to look for in the arguments: a slow ps changes nothing.
        with patch(MOD + ".signals._ps", side_effect=[b"/opt/bin/python3\n", b""]):
            self.assertFalse(signals.is_protected(5, self.cfg))

    def test_login_shells_are_protected(self):
        """Terminals start the shell as a login shell, and ps shows that one as -zsh."""
        for shown in ("-zsh", "-bash", "-/bin/zsh", "-fish", "/bin/ksh", "/bin/tcsh"):
            with self.subTest(shown), patch(MOD + ".signals._ps", return_value=shown.encode() + b"\n"):
                self.assertTrue(signals.is_protected(5, self.cfg))

    def test_a_shell_is_left_alone_when_the_command_it_waits_for_is_stopped(self):
        """The command in x=$(command) runs in the process group of the shell, also at a prompt."""
        shell = subprocess.Popen(["-sh", "-c", "x=$(sleep 300); exit 7"], executable="/bin/sh",
                                 env={**os.environ, "HOME": self._tmp.name}, start_new_session=True)
        self.addCleanup(self._reap, shell)

        def command():
            return next((row for row in signals._process_rows() if row["pgid"] == shell.pid
                         and os.path.basename(row["comm"]) == "sleep"), None)

        self.assertTrue(wait_for(lambda: command() is not None))
        worker, paused = command(), {}
        self.assertFalse(signals.pause_worker(worker, self.cfg, paused)["group_stopped"])
        self.assertTrue(wait_for(lambda: state_of(worker["pid"]).startswith("T")))
        self.assertFalse(state_of(shell.pid).startswith("T"))
        self.assertTrue(signals.terminate_worker(worker, self.cfg))
        self.assertEqual(shell.wait(timeout=90), 7)  # the shell went on to its next command


class InterruptedPauseTests(SafetyCase):
    def test_an_exit_signal_right_after_sigstop_still_resumes_the_worker(self):
        """The handler runs before pause_worker() returns: the pause must count already."""
        child = self.spawn()
        row, paused, real = self.row(child.pid), {}, os.killpg

        def stop_then_exit(pgid, signum):
            real(pgid, signum)
            if signum == signal.SIGSTOP:  # what install_fail_open_handlers does
                signals.resume_all_paused(self.cfg, paused)
                raise SystemExit(143)

        with patch("os.killpg", side_effect=stop_then_exit), self.assertRaises(SystemExit):
            signals.pause_worker(row, self.cfg, paused)
        self.assertTrue(wait_for(lambda: not state_of(child.pid).startswith("T"), timeout=10.0))
        self.assertEqual(load_paused_state(self.cfg), {})

    def test_a_pid_that_changed_hands_while_the_record_was_written_is_not_stopped(self):
        """The disk may take seconds. A stranger stopped now would never be recognised again."""
        child, paused, on_disk = self.spawn(), {}, []
        row = self.row(child.pid)

        def slow_save(records):
            on_disk.append(dict(records))
            identity.return_value = False
            return True

        with patch(MOD + ".signals.verified_lstart", return_value=True) as identity, \
                patch("os.killpg") as killpg, patch("os.kill") as kill:
            self.assertIsNone(signals.pause_worker(row, self.cfg, paused, save=slow_save))
        killpg.assert_not_called()
        kill.assert_not_called()
        self.assertEqual((paused, on_disk[-1]), ({}, {}))

    def test_a_failed_sigstop_leaves_no_record(self):
        child, paused = self.spawn(), {}
        row = self.row(child.pid)
        with patch("os.killpg", side_effect=PermissionError):
            self.assertIsNone(signals.pause_worker(row, self.cfg, paused))
        self.assertEqual((paused, load_paused_state(self.cfg)), ({}, {}))


class SingleGuardTests(SafetyCase):
    def test_a_second_apply_guard_refuses_and_touches_nothing(self):
        child = self.spawn()
        signals.pause_worker(self.row(child.pid), self.cfg, {})
        self.assertTrue(wait_for(lambda: state_of(child.pid).startswith("T")))
        before = load_paused_state(self.cfg)
        held = signals.acquire_guard_lock(self.cfg)
        self.assertIsNotNone(held)
        with patch("signal.signal"), patch("builtins.print"), \
                patch(MOD + ".cli.read_vm_telemetry") as telemetry:
            self.assertEqual(cli.run_guard(self.cfg, apply=True, iterations=1), 3)
            telemetry.assert_not_called()
        self.assertEqual(load_paused_state(self.cfg), before)
        os.close(held)
        again = signals.acquire_guard_lock(self.cfg)
        self.assertIsNotNone(again)
        os.close(again)
        self.assertEqual(signals.resume_all_paused(self.cfg), 1)

    def test_resume_all_does_not_rewrite_the_records_of_a_running_guard(self):
        """It could drop a record that the guard is adding at that moment."""
        child = self.spawn()
        signals.pause_worker(self.row(child.pid), self.cfg, {})
        before = load_paused_state(self.cfg)
        guard = signals.acquire_guard_lock(self.cfg)
        for expected in (before, {}):  # while a guard runs, and after it is gone
            os.kill(child.pid, signal.SIGSTOP)
            with patch("builtins.print"):
                self.assertEqual(cli.main(["resume-all", "--state-dir", self._tmp.name]), 0)
            self.assertTrue(wait_for(lambda: not state_of(child.pid).startswith("T"), timeout=10.0))
            self.assertEqual(load_paused_state(self.cfg), expected)
            if expected:
                os.close(guard)

    def test_dry_run_needs_no_lock(self):
        held = signals.acquire_guard_lock(self.cfg)
        self.addCleanup(os.close, held)
        with patch("builtins.print"), patch(MOD + ".cli.guard_step", return_value={}), \
                patch(MOD + ".cli.read_vm_telemetry", side_effect=lambda *a, **k: {"telemetry_valid": False}):
            self.assertEqual(cli.run_guard(self.cfg, apply=False, iterations=1), 0)


class LeaseIdentityTests(SafetyCase):
    """A small process is a pause candidate only because it holds a lease."""

    def candidates(self, **lease):
        atomic_write_json(self.cfg.path("lease-1.json"), lease)
        return [row["pid"] for row in signals.find_batch_workers(self.cfg) if row["leased"]]

    def test_only_the_recorded_process_is_a_leased_worker(self):
        child = self.spawn()
        row = self.row(child.pid)
        lease = {"pid": child.pid, "need_gb": 1.0, "role": "running", "start_time": row["start_time"]}
        self.assertEqual(self.candidates(**lease), [child.pid])
        # Left behind by a killed governed-run, PID since given to a stranger:
        self.assertEqual(self.candidates(**dict(lease, start_time=OTHER_TIME)), [])
        self.assertEqual(self.candidates(**dict(lease, start_time="")), [])

    def test_a_job_behind_a_shell_script_comes_before_an_unrelated_process(self):
        """The shell that governed-run started is protected; its large child is the job."""
        script, trainer = made_up_row(900001, 900001, 0.01), made_up_row(900002, 900001, 3.0)
        helper, stranger = made_up_row(900003, 900001, 0.1), made_up_row(900004, 900004, 9.0)
        lease = {"pid": script["pid"], "need_gb": 3.0, "role": "running", "start_time": script["start_time"]}
        with patch(MOD + ".signals._process_rows", return_value=[script, trainer, helper, stranger]), \
                patch(MOD + ".signals.read_active_leases", return_value={"leases": [lease]}), \
                patch(MOD + ".signals.is_protected", side_effect=lambda pid, cfg: pid == script["pid"]):
            order = [item["pid"] for item in signals.find_batch_workers(self.cfg)]
        self.assertEqual(order, [trainer["pid"], stranger["pid"]])  # the small helper is no candidate

    def test_a_minimum_size_out_of_reach_leaves_only_governed_jobs(self):
        """The documented way to keep the guard away from everything else."""
        child = self.spawn()
        lease = {"pid": child.pid, "need_gb": 1.0, "role": "running",
                 "start_time": self.row(child.pid)["start_time"]}
        atomic_write_json(self.cfg.path("lease-1.json"), lease)
        self.cfg.min_worker_rss_gb = 9999.0
        self.assertEqual([row["pid"] for row in signals.find_batch_workers(self.cfg)], [child.pid])

    def test_the_waiting_wrapper_itself_is_not_a_worker(self):
        child = self.spawn()
        row = self.row(child.pid)
        self.assertEqual(self.candidates(pid=child.pid, need_gb=1.0, role="pending",
                                         start_time=row["start_time"]), [])

    def test_a_slow_ps_does_not_cost_a_job_its_lease(self):
        with patch(MOD + ".signals._ps", side_effect=[b"", b"", b"Sun Dec 13 01:27:04 2026\n"]):
            self.assertEqual(signals.start_time_for_record(os.getpid()), "Sun Dec 13 01:27:04 2026")
        with patch(MOD + ".signals._ps", return_value=b"") as ps:
            self.assertEqual(signals.start_time_for_record(os.getpid()), "")
            self.assertLess(ps.call_count, 10)

    def test_a_lease_without_a_start_time_still_reserves_memory(self):
        child = self.spawn()
        lease = {"pid": child.pid, "need_gb": 3.0, "role": "pending", "start_time": ""}
        self.assertEqual(self.candidates(**lease), [])  # never a target...
        self.assertEqual(signals.outstanding_reservations(self.cfg), 3.0)  # ...but the promise holds
        self.candidates(**dict(lease, start_time=OTHER_TIME))
        self.assertEqual(signals.outstanding_reservations(self.cfg), 0.0)

    def test_a_malformed_lease_does_not_break_the_guard(self):
        self.assertEqual(self.candidates(pid=os.getpid(), need_gb="lots", role="running"), [])
        self.assertEqual(self.candidates(pid=os.getpid(), need_gb=None, role="running"), [])


if __name__ == "__main__":
    unittest.main()
