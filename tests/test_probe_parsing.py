"""Probe output from different macOS versions, and swap rates."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from apple_silicon_memory_governor import probes
from apple_silicon_memory_governor.config import GovernorConfig

MOD = "apple_silicon_memory_governor.probes"
GIB = 1024 ** 3

VM_STAT = b"""Mach Virtual Memory Statistics: (page size of 16384 bytes)
Pages free:                                   65536.
Pages active:                                131072.
Pages inactive:                              131072.
Pages speculative:                             1000.
Pages wired down:                            131072.
Pages purgeable:                               1000.
"Translation faults":                      54872437.
File-backed pages:                            65536.
Anonymous pages:                             196608.
Pages stored in compressor:                  400000.
Pages occupied by compressor:                 65536.
Swapins:                                    %d.
Swapouts:                                   %d.
"""

# Names answered by macOS 26.6 and 27.2.1.
SYSCTL_DOTTED = b"""vm.swapusage: total = 7168.00M  used = 6144.00M  free = 1024.00M  (encrypted)
vm.compressor.segment.total: 175440
vm.compressor.segment.limit: 838860
vm.compressor.segment.bad: 0
vm.compressor.pages_compressed: 1230972
vm.compressor.pages_compressed_limit: 13421760
vm.user_wire_limit: 13056700579
iogpu.wired_limit_mb: 0
kern.memorystatus_vm_pressure_level: 2
"""

# Names in the published XNU source; the dotted ones are unknown and skipped.
SYSCTL_UNDERSCORE = b"""vm.swapusage: total = 7168.00M  used = 6144.00M  free = 1024.00M  (encrypted)
vm.compressor_segment_limit: 246723
vm.compressor_segment_pages_compressed: 1973784
vm.compressor_segment_pages_compressed_limit: 7895136
vm.user_wire_limit: 13056700579
iogpu.wired_limit_mb: 0
kern.memorystatus_vm_pressure_level: 4
"""

GPU = b'"PerformanceStatistics" = {"In use system memory (driver)"=0,"Alloc system memory"=2147483648,"In use system memory"=1073741824}'


def fake_run(sysctl=SYSCTL_DOTTED, vm_stat=(VM_STAT % (100, 50),), gpu=GPU):
    pending = list(vm_stat)

    def run(cmd, timeout=2.0, env=None):
        if cmd[0] == "sysctl":
            return sysctl
        if cmd[0] == "vm_stat":
            return pending.pop(0) if len(pending) > 1 else pending[0]
        return gpu if cmd[0] == "ioreg" else b""
    return patch(MOD + ".run_bytes", side_effect=run)


class SysctlTests(unittest.TestCase):
    def test_dotted_names(self):
        with fake_run():
            kernel = probes.probe_kernel_sysctls()
        self.assertEqual(kernel["swap_used_bytes"], 6 * GIB)
        self.assertAlmostEqual(kernel["compressor_segment_pct"], 20.91, 1)
        self.assertEqual((kernel["compressor_pct_source"], kernel["vm_pressure"]), ("segments", "WARN"))

    def test_missing_names_do_not_shift_the_other_values(self):
        with fake_run(SYSCTL_UNDERSCORE):
            kernel = probes.probe_kernel_sysctls()
        self.assertEqual((kernel["vm_pressure"], kernel["vm_pressure_level"]), ("CRITICAL", 4))
        self.assertAlmostEqual(kernel["compressor_segment_pct"], 25.0, 1)
        self.assertEqual(kernel["compressor_pct_source"], "pages")
        self.assertEqual(kernel["compressor_segment_bad"], 0.0)
        self.assertEqual(kernel["user_wire_limit_bytes"], 13056700579)

    def test_no_output_is_invalid_not_zero_pressure(self):
        with fake_run(b"", (b"",), b""):
            self.assertFalse(probes.probe_kernel_sysctls()["sysctl_valid"])
            cfg = GovernorConfig(physical_memory_gb=16, state_dir=Path(tempfile.gettempdir()))
            self.assertFalse(probes.read_vm_telemetry(0.0, cfg=cfg)["telemetry_valid"])

    def test_probes_run_in_the_c_locale(self):
        out = probes.run_bytes(["/bin/sh", "-c", "printf %s \"$LC_ALL\""])
        self.assertEqual(out, b"C")


class GpuTests(unittest.TestCase):
    def setUp(self):
        saved = dict(probes._IOREG_CACHE)
        self.addCleanup(probes._IOREG_CACHE.update, saved)
        probes._IOREG_CACHE.update(ts=0.0, alloc=0.0, inuse=0.0)

    def test_the_accelerator_is_asked_directly(self):
        """0.1.1 dumped the whole registry (1.6-2.5 s here) inside a 2 s limit."""
        with fake_run() as run:
            gpu = probes.probe_ioreg()
        self.assertEqual((gpu["gpu_alloc_gb"], gpu["gpu_in_use_gb"], gpu["gpu_valid"]), (2.0, 1.0, True))
        commands = [call.args[0] for call in run.call_args_list]
        self.assertEqual(len(commands), 1)
        self.assertIn("IOAccelerator", commands[0])
        self.assertNotIn("-l", commands[0])

    def test_no_gpu_is_reported_as_such(self):
        with fake_run(gpu=b""):
            gpu = probes.probe_ioreg()
        self.assertEqual((gpu["gpu_alloc_gb"], gpu["gpu_valid"]), (0.0, False))


class TelemetryTests(unittest.TestCase):
    def setUp(self):
        self.cfg = GovernorConfig(physical_memory_gb=16, state_dir=Path(tempfile.gettempdir()))
        saved = dict(probes._SWAP_COUNTERS)

        def restore():
            probes._SWAP_COUNTERS.clear()
            probes._SWAP_COUNTERS.update(saved)
        self.addCleanup(restore)
        probes._SWAP_COUNTERS.clear()

    def test_committed_counts_ram_and_swap_once(self):
        with fake_run():
            metrics = probes.read_vm_telemetry(0.0, cfg=self.cfg)
        # wired 2 + anonymous 3 + compressor 1 + swap 6; file cache is not counted
        self.assertAlmostEqual(metrics["effective_committed_gb"], 12.0)
        self.assertAlmostEqual(metrics["headroom_gb"], 11.75)

    def test_idle_gpu_memory_is_not_added_twice(self):
        self.assertEqual(probes.compute_committed_gb(9.0, 45.0, 62.0, 17.0, 1.0), 80.0)
        self.assertEqual(probes.compute_committed_gb(60.0, 10.0, 62.0, 17.0, 1.0), 88.0)

    def test_rate_counts_pages_read_not_growth_of_used_swap(self):
        with fake_run(vm_stat=(VM_STAT % (100, 50), VM_STAT % (100100, 50))), \
                patch(MOD + ".time.sleep"), patch(MOD + ".time.monotonic", side_effect=[10.0, 12.0, 12.0, 12.0]):
            metrics = probes.read_vm_telemetry(0.3, cfg=self.cfg)
        self.assertEqual((metrics["swapins_per_sec"], metrics["swapouts_per_sec"]), (50000.0, 0.0))

    def test_guard_ticks_compare_with_the_previous_tick(self):
        clock = iter([10.0, 10.0, 12.0, 12.0, 500.0, 500.0])
        with fake_run(vm_stat=(VM_STAT % (0, 0), VM_STAT % (7000, 20), VM_STAT % (900000, 20))), \
                patch(MOD + ".time.monotonic", side_effect=lambda: next(clock)):
            rates = [probes.read_vm_telemetry(0.0, cfg=self.cfg) for _ in range(3)]
        self.assertEqual([item["swapins_per_sec"] for item in rates], [0.0, 3500.0, 0.0])
        self.assertEqual(rates[1]["swapouts_per_sec"], 10.0)

    def test_swap_files_are_counted_where_macos_keeps_them(self):
        with tempfile.TemporaryDirectory() as directory:
            new, old = Path(directory) / "new", Path(directory) / "old"
            new.mkdir()
            old.mkdir()
            (new / "swapfile0").touch()
            (new / "swapfile2").touch()
            (old / "sleepimage").touch()
            with patch(MOD + ".SWAP_DIRECTORIES", (new, old)):
                self.assertEqual(probes._swapfile_count(), 2)
            with patch(MOD + ".SWAP_DIRECTORIES", (Path(directory) / "none",)):
                self.assertEqual(probes._swapfile_count(), 0)


if __name__ == "__main__":
    unittest.main()
