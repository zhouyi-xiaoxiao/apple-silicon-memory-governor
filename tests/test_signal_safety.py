"""Never signal a stranger, never leave a stopped process behind.

Every signal in this file goes to processes the test started itself.
"""
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from apple_silicon_memory_governor import cli, signals
from apple_silicon_memory_governor.config import GovernorConfig
from apple_silicon_memory_governor.state import atomic_write_json, load_paused_state

MOD = "apple_silicon_memory_governor"
OTHER_TIME = "Thu Jan 1 00:00:00 1970"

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
        patience = patch.object(signals, "PS_TIMEOUT_SEC", 60.0)  # a busy test machine is not the subject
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
        for later, expected in ((False, True), (None, False)):
            with patch(MOD + ".signals.verified_lstart", side_effect=[True, later]), \
                    patch(MOD + ".signals._has_exited", return_value=False):
                self.assertIs(signals.terminate_worker(row, self.cfg), expected)
            self.assertIsNone(child.poll())
        self.assertTrue(signals.terminate_worker(row, self.cfg))  # unchanged identity: escalates
        self.assertEqual(child.wait(timeout=90), -signal.SIGKILL)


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

    def test_an_empty_group_is_simply_forgotten(self):
        child = self.spawn()
        signals.pause_worker(self.row(child.pid), self.cfg, {})
        os.kill(child.pid, signal.SIGKILL)
        child.wait(timeout=90)
        self.assertEqual(signals.resume_all_paused(self.cfg), 0)
        self.assertEqual(load_paused_state(self.cfg), {})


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
