"""``asmg selftest`` must be able to fail."""
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from apple_silicon_memory_governor import cli, selftest, signals
from apple_silicon_memory_governor.config import GovernorConfig

MOD = "apple_silicon_memory_governor.selftest"
GIB = 1024 ** 3
GOOD_VM = {"page_size": 16384.0, "wired_bytes": 2.0 * GIB, "anonymous_bytes": 5.0 * GIB,
           "compressed_bytes": 1.0 * GIB, "valid": 1.0}
GOOD_KERNEL = {"sysctl_valid": True, "swap_used_bytes": 1.0 * GIB, "swap_total_bytes": 2.0 * GIB,
               "compressor_pct_source": "segments", "compressor_segment_pct": 12.0,
               "vm_pressure_level": 1, "vm_pressure": "NORMAL"}
GOOD_GPU = {"gpu_valid": True, "gpu_alloc_gb": 1.0, "gpu_in_use_gb": 0.5}
PASS = {"name": "pause_resume", "status": "ok", "detail": ""}


class SelftestTests(unittest.TestCase):
    def setUp(self):
        self.cfg = GovernorConfig(physical_memory_gb=16, state_dir=Path(tempfile.gettempdir()) / "asmg-unused")
        patience = patch.object(signals, "PS_TIMEOUT_SEC", 900.0)  # a busy test machine is not the subject
        patience.start()
        self.addCleanup(patience.stop)

    def run_with(self, vm=GOOD_VM, kernel=GOOD_KERNEL, gpu=GOOD_GPU, volume=Path("/"), pause=PASS,
                 footprint=0.02, platform="darwin"):
        with patch(MOD + ".probe_vm_stat", return_value=vm), \
                patch(MOD + ".probe_kernel_sysctls", return_value=kernel), \
                patch(MOD + ".probe_ioreg", return_value=gpu), \
                patch(MOD + "._swap_directory", return_value=volume), \
                patch(MOD + "._disk_free_gb", return_value=100.0), \
                patch(MOD + ".process_footprint_gb", return_value=footprint), \
                patch(MOD + ".check_pause_resume", return_value=pause):
            result = selftest.run_selftest(self.cfg, platform=platform)
        return result["selftest"], {check["name"]: check["status"] for check in result["checks"]}

    def test_all_good(self):
        passed, checks = self.run_with()
        self.assertTrue(passed)
        self.assertEqual(set(checks.values()), {"ok"})
        self.assertEqual(len(checks), 9)

    def test_each_unreadable_or_implausible_probe_fails(self):
        broken = {
            "vm_stat": [{"vm": dict(GOOD_VM, valid=0.0)}, {"vm": dict(GOOD_VM, anonymous_bytes=90.0 * GIB)},
                        {"vm": dict(GOOD_VM, page_size=1.0)}],
            "swap": [{"kernel": dict(GOOD_KERNEL, sysctl_valid=False)},
                     {"kernel": dict(GOOD_KERNEL, swap_used_bytes=9.0 * GIB)}],
            "compressor": [{"kernel": dict(GOOD_KERNEL, compressor_pct_source="none")},
                           {"kernel": dict(GOOD_KERNEL, compressor_segment_pct=140.0)}],
            "pressure_level": [{"kernel": dict(GOOD_KERNEL, vm_pressure_level=0)}],
            "gpu": [{"gpu": dict(GOOD_GPU, gpu_alloc_gb=900.0)}],
            "swap_volume": [{"volume": None}],
            "footprint": [{"footprint": None}, {"footprint": 0.0}, {"footprint": 99.0}],
            "pause_resume": [{"pause": dict(PASS, status="failed")}],
        }
        for name, cases in broken.items():
            for case in cases:
                with self.subTest(name=name, case=case):
                    passed, checks = self.run_with(**case)
                    self.assertFalse(passed)
                    self.assertEqual([key for key, status in checks.items() if status == "failed"], [name])

    def test_a_mac_without_gpu_statistics_can_pass(self):
        passed, checks = self.run_with(gpu=dict(GOOD_GPU, gpu_valid=False))
        self.assertEqual((passed, checks["gpu"]), (True, "skipped"))

    def test_other_systems_skip_the_probes_but_not_the_signals(self):
        passed, checks = self.run_with(platform="linux")
        self.assertTrue(passed)
        self.assertEqual({key for key, status in checks.items() if status == "ok"}, {"pause_resume"})

    def test_pause_and_resume_a_real_child(self):
        started = []
        real = subprocess.Popen

        def spy(*args, **kwargs):
            process = real(*args, **kwargs)
            started.append(process)
            return process

        with patch(MOD + ".subprocess.Popen", side_effect=spy):
            result = selftest.check_pause_resume(timeout=60.0)
        self.assertEqual(result["status"], "ok", result)
        own = [process for process in started if process.args[0] == sys.executable]
        self.assertEqual(len(own), 1)
        self.assertIsNotNone(own[0].returncode)  # and it is gone afterwards

    def test_a_pause_that_does_nothing_is_noticed(self):
        with patch("os.killpg"):
            result = selftest.check_pause_resume(timeout=2.0)
        self.assertEqual(result["status"], "failed")

    def test_a_silent_ps_is_named_as_the_reason(self):
        with patch("apple_silicon_memory_governor.signals._ps", return_value=b""):
            result = selftest.check_pause_resume(timeout=0.2)
        self.assertEqual(result["status"], "failed")
        self.assertIn("ps did not answer", result["detail"])

    def test_exit_code(self):
        for passed, code in ((True, 0), (False, 1)):
            out = io.StringIO()
            with patch("apple_silicon_memory_governor.cli.run_selftest",
                       return_value={"selftest": passed, "checks": []}), \
                    patch.dict(os.environ, {"ASMG_AVAILABLE_SWAP_GB": "500"}), \
                    contextlib.redirect_stdout(out):
                self.assertEqual(cli.main(["selftest"]), code)
            self.assertIs(json.loads(out.getvalue())["selftest"], passed)


if __name__ == "__main__":
    unittest.main()
