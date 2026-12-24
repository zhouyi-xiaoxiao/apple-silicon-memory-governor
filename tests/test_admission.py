"""``--need-gb`` is compared with the memory that is left."""
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from apple_silicon_memory_governor import admission, cli, runner, signals
from apple_silicon_memory_governor.admission import admit, evaluate_admission
from apple_silicon_memory_governor.config import GovernorConfig
from apple_silicon_memory_governor.state import atomic_write_json

MOD = "apple_silicon_memory_governor"


def sample(committed=8.0, valid=True, swap=0.0, seg=0.0, level=1, rate=0.0):
    return {"telemetry_valid": valid, "effective_committed_gb": committed, "swap_used_gb": swap,
            "compressor_segment_pct": seg, "vm_pressure_level": level, "swapins_per_sec": rate,
            "wired_projected_gb": 0.0, "disk_free_gb": 500.0}


class AdmissionCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        self.cfg = GovernorConfig(physical_memory_gb=16, state_dir=self.dir, admission_poll_sec=0.05)

    def telemetry(self, *samples):
        """Feed samples in order; the last one repeats."""
        queue = list(samples)
        return patch(MOD + ".admission.read_vm_telemetry",
                     side_effect=lambda *a, **k: queue.pop(0) if len(queue) > 1 else queue[0])


class DecisionTests(AdmissionCase):
    def decide(self, need, reserved=0.0, **kwargs):
        return evaluate_admission(need, sample(**kwargs), self.cfg, reserved)

    def test_need_is_added_to_what_is_in_use(self):
        self.assertTrue(self.decide(15.0))                        # 8 + 15 <= 23.75
        refused = self.decide(16.0)                               # 8 + 16 >  23.75
        self.assertFalse(refused)
        self.assertEqual((refused.reason, refused.projected_gb), ("over_limit", 24.0))

    def test_reservations_count(self):
        self.assertTrue(self.decide(10.0, reserved=5.0))
        self.assertEqual(self.decide(10.0, reserved=6.0).reason, "over_limit")

    def test_pressure_refuses_even_a_small_job(self):
        self.assertEqual(self.decide(0.1, seg=82.0).reason, "pressure")
        self.assertEqual(self.decide(0.1, seg=95.0).reason, "pressure")
        self.assertEqual(self.decide(0.1, swap=12.5, level=2).reason, "pressure")
        self.assertEqual(self.decide(0.1, rate=9000.0, level=2).reason, "swap_storm")

    def test_critical_kernel_pressure_refuses_below_every_line(self):
        self.assertEqual(self.decide(0.1, level=4).reason, "pressure")
        self.assertTrue(self.decide(0.1, level=2))  # WARN is everyday life on a small Mac

    def test_unreadable_telemetry_and_impossible_sizes(self):
        self.assertEqual(self.decide(1.0, valid=False).reason, "telemetry_unavailable")
        self.assertEqual(self.decide(500.0).reason, "exceeds_pool")

    def test_need_must_be_a_number(self):
        for need in (float("nan"), float("inf"), -1.0):
            with self.assertRaises(ValueError):
                self.decide(need)


class WaitTests(AdmissionCase):
    def test_refuses_after_the_wait_by_default(self):
        started = time.monotonic()
        with self.telemetry(sample(committed=22.0)):
            decision = admit(8.0, self.cfg, wait_sec=0.3)
        self.assertFalse(decision)
        self.assertFalse(decision.forced)
        self.assertGreaterEqual(decision.waited_sec, 0.3)
        self.assertLess(time.monotonic() - started, 20.0)

    def test_can_be_told_to_run_anyway(self):
        with self.telemetry(sample(committed=22.0)):
            decision = admit(8.0, self.cfg, wait_sec=0.0, on_timeout="run")
        self.assertTrue(decision)
        self.assertTrue(decision.forced)
        self.assertEqual(decision.reason, "over_limit")

    def test_starts_as_soon_as_there_is_room(self):
        waits = []
        with self.telemetry(sample(committed=22.0), sample(committed=22.0), sample(committed=4.0)):
            decision = admit(8.0, self.cfg, wait_sec=60.0, on_wait=waits.append)
        self.assertTrue(decision)
        self.assertFalse(decision.forced)
        self.assertEqual(len(waits), 1)

    def test_an_impossible_request_does_not_sit_out_the_wait(self):
        with self.telemetry(sample()):
            decision = admit(500.0, self.cfg, wait_sec=3600.0)
        self.assertEqual((bool(decision), decision.reason), (False, "exceeds_pool"))

    def test_blind_telemetry_is_refused_after_a_few_samples(self):
        with self.telemetry(sample(valid=False)):
            decision = admit(1.0, self.cfg, wait_sec=3600.0)
        self.assertEqual((bool(decision), decision.reason), (False, "telemetry_unavailable"))

    def test_one_unreadable_sample_is_forgiven(self):
        with self.telemetry(sample(valid=False), sample()):
            self.assertTrue(admit(1.0, self.cfg, wait_sec=60.0))

    def test_two_requests_cannot_both_take_the_last_room(self):
        """Measuring and reserving is one step, also between threads or processes."""
        results = []

        def reserved(cfg):
            return sum(json.loads(path.read_text())["need_gb"] for path in self.dir.glob("lease-*.json"))

        def request(name):
            results.append(admit(10.0, self.cfg, wait_sec=0.0, lease=self.dir / f"lease-{name}.json"))

        def slow_sample(*_args, **_kwargs):
            time.sleep(0.1)
            return sample(committed=8.0)

        with patch(MOD + ".admission.read_vm_telemetry", side_effect=slow_sample), \
                patch(MOD + ".admission.outstanding_reservations", side_effect=reserved), \
                patch(MOD + ".admission.start_time_for_record", return_value="x"):
            threads = [threading.Thread(target=request, args=(name,)) for name in "ab"]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        self.assertEqual(sorted(bool(item) for item in results), [False, True])


class ReservationTests(AdmissionCase):
    ROWS = [
        {"pid": 100, "pgid": 100, "start_time": "Mon Jan 5 09:00:00 2026", "rss_gb": 3.0},
        {"pid": 101, "pgid": 100, "start_time": "Mon Jan 5 09:00:01 2026", "rss_gb": 1.0},
        {"pid": 200, "pgid": 200, "start_time": "Mon Jan 5 10:00:00 2026", "rss_gb": 0.1},
    ]

    def reserved(self, *leases, rows=None, footprints=None):
        with patch(MOD + ".signals.read_active_leases", return_value={"leases": list(leases)}), \
                patch(MOD + ".signals.process_footprint_gb", side_effect=(footprints or {}).get), \
                patch(MOD + ".signals._process_rows", return_value=self.ROWS if rows is None else rows):
            return signals.outstanding_reservations(self.cfg)

    def test_a_running_job_reserves_only_what_it_has_not_used(self):
        lease = {"pid": 100, "start_time": "Mon Jan 5 09:00:00 2026", "need_gb": 10.0, "role": "running"}
        self.assertAlmostEqual(self.reserved(lease), 6.0)
        self.assertAlmostEqual(self.reserved(dict(lease, need_gb=2.0)), 0.0)

    def test_what_a_job_uses_is_its_footprint_not_its_resident_size(self):
        lease = {"pid": 100, "start_time": "Mon Jan 5 09:00:00 2026", "need_gb": 10.0, "role": "running"}
        # GPU, compressed and swapped memory shows up in the telemetry but not in ps:
        self.assertAlmostEqual(self.reserved(lease, footprints={100: 8.0, 101: 1.5}), 0.5)
        # Pages of a mapped file show up in ps but not in the telemetry:
        self.assertAlmostEqual(self.reserved(lease, footprints={100: 0.5, 101: 0.5}), 9.0)

    def test_a_pending_job_reserves_everything(self):
        lease = {"pid": 200, "start_time": "Mon Jan 5 10:00:00 2026", "need_gb": 10.0, "role": "pending"}
        self.assertAlmostEqual(self.reserved(lease), 10.0)

    def test_a_stale_lease_whose_pid_was_reused_reserves_nothing(self):
        lease = {"pid": 100, "start_time": "Sun Jan 4 09:00:00 2026", "need_gb": 10.0, "role": "running"}
        self.assertEqual(self.reserved(lease), 0.0)

    def test_everything_stays_reserved_when_ps_is_silent(self):
        lease = {"pid": 100, "start_time": "Mon Jan 5 09:00:00 2026", "need_gb": 10.0, "role": "running"}
        self.assertEqual(self.reserved(lease, rows=[]), 10.0)


class CommandLineTests(AdmissionCase):
    def asmg(self, *argv, metrics=None):
        out = io.StringIO()
        with patch.dict(os.environ, {"ASMG_PHYSICAL_MEMORY_GB": "16", "ASMG_AVAILABLE_SWAP_GB": "500"}), \
                self.telemetry(metrics or sample()), contextlib.redirect_stdout(out):
            code = cli.main([*argv, "--state-dir", str(self.dir)])
        return code, json.loads(out.getvalue())

    def test_500_gb_is_refused(self):
        code, answer = self.asmg("admit", "--need-gb", "500")
        self.assertEqual(code, 1)
        self.assertIs(answer["admitted"], False)

    def test_a_fitting_job_is_admitted(self):
        code, answer = self.asmg("admit", "--need-gb", "4")
        self.assertEqual((code, answer["admitted"], answer["reason"]), (0, True, "fits"))

    def test_on_timeout_run_is_visible_in_the_answer(self):
        code, answer = self.asmg("admit", "--need-gb", "500", "--on-timeout", "run")
        self.assertEqual((code, answer["admitted"], answer["forced"]), (0, True, True))

    def test_ctrl_c_ends_a_wait_without_a_traceback(self):
        def pressed(*_args, **_kwargs):
            raise KeyboardInterrupt
        err = io.StringIO()
        with patch.dict(os.environ, {"ASMG_PHYSICAL_MEMORY_GB": "16", "ASMG_AVAILABLE_SWAP_GB": "500"}), \
                patch(MOD + ".admission.time.sleep", side_effect=pressed), \
                self.telemetry(sample(committed=22.0)), contextlib.redirect_stderr(err):
            state = ["--state-dir", str(self.dir)]
            self.assertEqual(cli.main(["admit", "--need-gb", "8", "--wait-sec", "60", *state]), 130)
            self.assertEqual(runner.main(["--need-gb", "8", *state, "--", "true"]), 130)
        self.assertIn("not started", err.getvalue())
        self.assertEqual(list(self.dir.glob("lease-*")), [])
        with patch(MOD + ".cli.run_guard", side_effect=pressed):
            self.assertEqual(cli.main(["guard", *state]), 130)

    def test_nonsense_sizes_are_usage_errors(self):
        for text in ("nan", "-3", "lots"):
            with self.subTest(text=text), contextlib.redirect_stderr(io.StringIO()), \
                    self.assertRaises(SystemExit) as caught:
                cli.main(["admit", "--need-gb=" + text])
            self.assertEqual(caught.exception.code, 2)


class GovernedRunTests(AdmissionCase):
    def run_command(self, metrics, **kwargs):
        marker = self.dir / "ran"
        command = [sys.executable, "-c", f"open({str(marker)!r}, 'w').close()"]
        err = io.StringIO()
        with self.telemetry(metrics), patch("signal.signal"), contextlib.redirect_stderr(err):
            code = runner.run_command(command, 8.0, self.cfg, **kwargs)
        return code, marker.exists(), err.getvalue()

    def test_a_refused_command_is_never_started(self):
        code, ran, message = self.run_command(sample(committed=22.0), wait_sec=0.0)
        self.assertEqual((code, ran), (75, False))
        self.assertIn("not started", message)
        self.assertEqual(list(self.dir.glob("lease-*")), [])

    def test_on_timeout_run_starts_it_and_says_so(self):
        code, ran, message = self.run_command(sample(committed=22.0), wait_sec=0.0, on_timeout="run")
        self.assertEqual((code, ran), (0, True))
        self.assertIn("starting anyway", message)

    def test_a_command_that_ends_at_once_keeps_its_exit_code(self):
        """macOS answers "no such process" for a child that has already ended."""
        real = subprocess.Popen

        def ended(*args, **kwargs):
            process = real(*args, **kwargs)
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                try:
                    os.getpgid(process.pid)
                except ProcessLookupError:
                    break
                time.sleep(0.01)
            return process

        for command, expected in ((["true"], 0), (["false"], 1)):
            with self.telemetry(sample()), patch("signal.signal"), \
                    patch(MOD + ".runner.subprocess.Popen", side_effect=ended):
                self.assertEqual(runner.run_command(command, 1.0, self.cfg), expected)

    def test_a_fitting_command_runs_quietly(self):
        code, ran, message = self.run_command(sample())
        self.assertEqual((code, ran, message), (0, True, ""))
        self.assertEqual(list(self.dir.glob("lease-*")), [])

    def test_lease_records_the_identity_of_the_child(self):
        seen = []

        def spy(path, data, *args, **kwargs):
            seen.append(dict(data))
            return atomic_write_json(path, data, *args, **kwargs)

        with self.telemetry(sample()), patch("signal.signal"), \
                patch(MOD + ".admission.atomic_write_json", side_effect=spy), \
                patch(MOD + ".runner.atomic_write_json", side_effect=spy):
            runner.run_command([sys.executable, "-c", "import time; time.sleep(1)"], 1.0, self.cfg)
        self.assertEqual([item["role"] for item in seen], ["pending", "running"])
        self.assertEqual(seen[0]["pid"], os.getpid())
        self.assertEqual(len(seen[1]["start_time"].split()), 5)

    def test_exit_code_of_the_real_command_line(self):
        env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
               "ASMG_PHYSICAL_MEMORY_GB": "16", "ASMG_AVAILABLE_SWAP_GB": "500"}
        done = subprocess.run(
            [sys.executable, "-m", MOD + ".runner", "--need-gb", "500", "--state-dir", str(self.dir),
             "--", sys.executable, "-c", "print('started')"],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120, check=False)
        self.assertEqual((done.returncode, done.stdout), (75, b""))


if __name__ == "__main__":
    unittest.main()
