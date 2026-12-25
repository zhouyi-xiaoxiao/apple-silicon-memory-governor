"""Self-test: can every probe be read, and does pause/resume work here?

The only process that is ever signalled is one this module starts itself.
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

from . import signals
from .config import GovernorConfig
from .probes import (GIB, _disk_free_gb, _swap_directory, probe_ioreg,
                     probe_kernel_sysctls, probe_vm_stat, process_footprint_gb)

OK, FAILED, SKIPPED = "ok", "failed", "skipped"


def _result(name: str, status: str, detail: str) -> dict[str, Any]:
    return {"name": name, "status": status, "detail": detail}


def _check(name: str, passed: bool, detail: str) -> dict[str, Any]:
    return _result(name, OK if passed else FAILED, detail)


def check_physical_memory(cfg: GovernorConfig) -> dict[str, Any]:
    ram = cfg.physical_memory_gb
    return _check("physical_memory", 4 <= ram <= 2048, f"{ram:g} GiB")


def check_vm_stat(cfg: GovernorConfig) -> dict[str, Any]:
    sample = probe_vm_stat()
    if not sample["valid"]:
        return _result("vm_stat", FAILED, "no output")
    used = (sample["wired_bytes"] + sample["anonymous_bytes"] + sample["compressed_bytes"]) / GIB
    plausible = (sample["page_size"] in (4096, 16384) and sample["wired_bytes"] > 0
                 and 0 < used <= cfg.physical_memory_gb * 1.05)
    return _check("vm_stat", plausible,
                  f"page size {sample['page_size']:g}, wired + anonymous + compressor {used:.2f} GiB")


def check_swap(kernel: dict[str, Any]) -> dict[str, Any]:
    if not kernel["sysctl_valid"]:
        return _result("swap", FAILED, "vm.swapusage not readable")
    used, total = kernel["swap_used_bytes"] / GIB, kernel["swap_total_bytes"] / GIB
    return _check("swap", 0 <= used <= total + 0.01, f"{used:.2f} of {total:.2f} GiB in use")


def check_compressor(kernel: dict[str, Any]) -> dict[str, Any]:
    source, percent = kernel["compressor_pct_source"], kernel["compressor_segment_pct"]
    if source == "none":
        return _result("compressor", FAILED, "no known compressor sysctl answered")
    return _check("compressor", 0 <= percent <= 100, f"{percent:.2f}% of the kernel limit ({source})")


def check_pressure_level(kernel: dict[str, Any]) -> dict[str, Any]:
    return _check("pressure_level", kernel["vm_pressure_level"] in (1, 2, 4), kernel["vm_pressure"])


def check_gpu(cfg: GovernorConfig) -> dict[str, Any]:
    sample = probe_ioreg()
    if not sample["gpu_valid"]:
        # Virtual machines have no Apple GPU; memory lines work without it.
        return _result("gpu", SKIPPED, "no IOAccelerator statistics")
    return _check("gpu", 0 <= sample["gpu_alloc_gb"] <= cfg.physical_memory_gb * 1.5,
                  f"{sample['gpu_alloc_gb']:.2f} GiB allocated, {sample['gpu_in_use_gb']:.2f} GiB in use")


def check_footprint(cfg: GovernorConfig) -> dict[str, Any]:
    used = process_footprint_gb(os.getpid())
    if used is None:
        return _result("footprint", FAILED, "proc_pid_rusage did not answer")
    return _check("footprint", 0 < used <= cfg.physical_memory_gb, f"{used:.3f} GiB in this process")


def check_swap_volume() -> dict[str, Any]:
    directory = _swap_directory()
    if directory is None:
        return _result("swap_volume", FAILED, "swap directory not found")
    free = _disk_free_gb(Path("/"))
    return _check("swap_volume", free > 0, f"{free:.1f} GiB free on {directory}")


def _wait_for(predicate: Callable[[], bool], timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()


def _is_stopped(pid: int) -> bool:
    return signals.process_state(pid).startswith("T")


def check_pause_resume(timeout: float = 15.0) -> dict[str, Any]:
    """Stop and resume one child of our own through the real code path."""
    name = "pause_resume"
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"],
                             start_new_session=True, stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        with tempfile.TemporaryDirectory(prefix="asmg-selftest-") as directory:
            # An own state directory, and no name protection: the child is a
            # plain Python that a user's protection list may well cover.
            cfg = GovernorConfig(state_dir=Path(directory), protected_basenames=frozenset(),
                                 protected_arg_substrings=())
            table: list[dict[str, Any]] = []
            rows: list[dict[str, Any]] = []

            def visible() -> bool:
                table[:] = signals._process_rows()
                rows[:] = [row for row in table if row["pid"] == child.pid]
                return bool(rows) and rows[0]["pgid"] == child.pid

            if not _wait_for(visible, timeout):
                return _result(name, FAILED, "ps did not list the test process" if table else
                               f"ps did not answer within {signals.PS_TIMEOUT_SEC:g} s; "
                               "a guard could not act on this machine right now either")
            if signals.pause_worker(rows[0], cfg, {}) is None:
                return _result(name, FAILED, "the test process could not be paused")
            if not _wait_for(lambda: _is_stopped(child.pid), timeout):
                return _result(name, FAILED, "SIGSTOP had no effect")
            if signals.resume_all_paused(cfg) != 1:
                return _result(name, FAILED, "the test process was not resumed")
            if not _wait_for(lambda: not _is_stopped(child.pid), timeout):
                return _result(name, FAILED, "SIGCONT had no effect")
            return _check(name, child.poll() is None, "own child process stopped and resumed")
    finally:
        for signum in (signal.SIGCONT, signal.SIGKILL):
            try:
                os.kill(child.pid, signum)
            except OSError:
                pass
        child.wait()


def run_selftest(cfg: GovernorConfig, platform: str = sys.platform) -> dict[str, Any]:
    """Run every check. ``selftest`` is true when nothing failed."""
    if platform == "darwin":
        kernel = probe_kernel_sysctls()
        checks = [check_physical_memory(cfg), check_vm_stat(cfg), check_swap(kernel),
                  check_compressor(kernel), check_pressure_level(kernel), check_gpu(cfg),
                  check_footprint(cfg), check_swap_volume()]
    else:
        checks = [_result(name, SKIPPED, f"macOS only, this is {platform}") for name in (
            "physical_memory", "vm_stat", "swap", "compressor", "pressure_level", "gpu",
            "footprint", "swap_volume")]
    checks.append(check_pause_resume())
    return {"selftest": all(check["status"] != FAILED for check in checks), "checks": checks}
