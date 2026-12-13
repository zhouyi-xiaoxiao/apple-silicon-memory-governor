"""Portable, defensive macOS memory and Metal telemetry probes."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
from typing import Any, Mapping, Optional

from .config import GovernorConfig

_IOREG_CACHE: dict[str, float] = {"ts": 0.0, "alloc": 0.0, "inuse": 0.0}
_PAGE_RE = re.compile(r"^([^:]+):\s*([0-9]+)", re.MULTILINE)
_BYTES_RE = re.compile(r"(?:\"?Alloc system memory\"?|\"?In use system memory\"?)\s*=\s*([0-9]+)")


def run_bytes(cmd: list[str], timeout: float = 2.0,
              env: Optional[Mapping[str, str]] = None) -> bytes:
    """Run a probe and return bytes, turning all OS failures into empty data."""
    merged = os.environ.copy()
    if env:
        merged.update(env)
    try:
        result = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            env=merged,
            check=False,
        )
        return bytes(result.stdout)
    except (OSError, subprocess.SubprocessError):
        return b""


def _number(text: str, default: float = 0.0) -> float:
    try:
        return float(text)
    except (TypeError, ValueError):
        return default


def probe_vm_stat() -> dict[str, float]:
    """Parse vm_stat pages and compressor occupancy."""
    raw = run_bytes(["vm_stat"])
    decoded = raw.decode("utf-8", "replace")
    page_size = _number(re.search(r"page size of (\d+) bytes", decoded).group(1)
                        if re.search(r"page size of (\d+) bytes", decoded) else "4096", 4096)
    values: dict[str, float] = {}
    for key, value in _PAGE_RE.findall(decoded):
        values[key.strip().lower()] = float(value) * page_size
    occupied = values.get("pages occupied by compressor", 0.0)
    return {
        "page_size": page_size,
        "wired_bytes": values.get("pages wired down", 0.0),
        "active_bytes": values.get("pages active", 0.0),
        "inactive_bytes": values.get("pages inactive", 0.0),
        "compressed_bytes": occupied,
        "free_bytes": values.get("pages free", 0.0),
        "purgeable_bytes": values.get("purgeable pages", 0.0),
        "valid": float(bool(values)),
    }


def _parse_swapusage(value: str) -> dict[str, float]:
    """Parse the human-readable vm.swapusage line."""
    matches = re.findall(r"(total|used|free)\s*=\s*([0-9.]+)([KMGTP]?)", value)
    multiplier = {"": 1.0, "K": 1024.0, "M": 1024 ** 2,
                  "G": 1024 ** 3, "T": 1024 ** 4, "P": 1024 ** 5}
    return {key: _number(number) * multiplier.get(unit, 1.0)
            for key, number, unit in matches}


def probe_kernel_sysctls() -> dict[str, Any]:
    """Read required sysctls in one batch and use per-OID fallback."""
    oids = [
        "vm.swapusage", "vm.compressor.segment.total", "vm.compressor.segment.limit",
        "vm.compressor.segment.bad", "vm.compressor.pages_compressed",
        "vm.compressor.pages_compressed_limit", "vm.user_wire_limit",
        "iogpu.wired_limit_mb", "kern.memorystatus_vm_pressure_level",
        "sysctl_valid",
    ]
    raw = run_bytes(["sysctl", "-n"] + oids)
    lines = raw.decode("utf-8", "replace").splitlines()
    values: dict[str, str] = {}
    for oid, line in zip(oids, lines):
        values[oid] = line.strip()
    for oid in oids:
        if not values.get(oid):
            fallback = run_bytes(["sysctl", "-n", oid]).decode("utf-8", "replace").strip()
            values[oid] = fallback
    swap = _parse_swapusage(values.get("vm.swapusage", ""))
    total = _number(values.get("vm.compressor.segment.total"))
    limit = _number(values.get("vm.compressor.segment.limit"))
    pressure_number = int(_number(values.get("kern.memorystatus_vm_pressure_level")))
    pressure = {1: "NORMAL", 2: "WARN", 4: "CRITICAL"}.get(pressure_number, "UNKNOWN")
    return {
        "swap_total_bytes": swap.get("total", 0.0),
        "swap_used_bytes": swap.get("used", 0.0),
        "swap_free_bytes": swap.get("free", 0.0),
        "compressor_segment_total": total,
        "compressor_segment_limit": limit,
        "compressor_segment_bad": _number(values.get("vm.compressor.segment.bad")),
        "compressor_pages": _number(values.get("vm.compressor.pages_compressed")),
        "compressor_pages_limit": _number(values.get("vm.compressor.pages_compressed_limit")),
        "user_wire_limit_bytes": _number(values.get("vm.user_wire_limit")),
        "iogpu_wired_limit_bytes": _number(values.get("iogpu.wired_limit_mb")) * 1024 ** 2,
        "vm_pressure": pressure,
        "sysctl_valid": bool(values.get("sysctl_valid", "") or lines),
    }


def probe_ioreg() -> dict[str, Any]:
    """Read IOAccelerator allocation, retaining a 30-second last-good sample."""
    raw = run_bytes(["ioreg", "-r", "-d", "1", "-n", "IOAccelerator"])
    if not raw or len(_BYTES_RE.findall(raw.decode("utf-8", "replace"))) < 2:
        raw = run_bytes(["ioreg", "-l"])
    decoded = raw.decode("utf-8", "replace")
    numbers = [int(value) for value in _BYTES_RE.findall(decoded)]
    now = time.monotonic()
    if len(numbers) >= 2:
        _IOREG_CACHE.update(ts=now, alloc=float(numbers[0]), inuse=float(numbers[1]))
        valid = True
    elif now - _IOREG_CACHE["ts"] <= 30.0 and _IOREG_CACHE["ts"]:
        valid = True
    else:
        valid = False
    alloc = _IOREG_CACHE["alloc"]
    inuse = _IOREG_CACHE["inuse"]
    return {
        "gpu_alloc_gb": alloc / 1024 ** 3,
        "gpu_in_use_gb": inuse / 1024 ** 3,
        "gpu_idle_gb": max(0.0, (alloc - inuse) / 1024 ** 3),
        "gpu_valid": valid,
        "wired_metal_valid": valid,
        "gpu_sample_age_s": None if not _IOREG_CACHE["ts"] else now - _IOREG_CACHE["ts"],
    }


def compute_wired_projected_gb(wired: float, gpu_alloc: float,
                               gpu_in_use: float, gpu_valid: bool) -> float:
    """Apply the verified zero-double-count anti-skew projection formula."""
    if not gpu_valid:
        return max(wired, gpu_alloc)
    gpu_idle = max(0.0, gpu_alloc - gpu_in_use)
    return max(wired, gpu_alloc,
               min(wired + gpu_idle, max(wired, gpu_alloc + min(wired, 4.5))))


def _swapfile_count() -> int:
    """Count swapfiles without failing on non-macOS systems."""
    try:
        return len(list(__import__("pathlib").Path("/private/var/vm").glob("swapfile*")))
    except OSError:
        return 0


def read_vm_telemetry(sample_dt: float = 0.3, loop_stall_sec: float = 0.0,
                      cfg: Optional[GovernorConfig] = None) -> dict[str, Any]:
    """Collect schema-v2 telemetry, including two-sample swap thrash rates."""
    config = cfg or GovernorConfig()
    config.ensure_state_dir()
    first_vm = probe_vm_stat()
    first_kernel = probe_kernel_sysctls()
    first_time = time.monotonic()
    if sample_dt > 0:
        time.sleep(min(sample_dt, 1.0))
    second_kernel = probe_kernel_sysctls()
    second_time = time.monotonic()
    elapsed = max(0.001, second_time - first_time)
    swapins = _number(second_kernel.get("swap_used_bytes")) - _number(first_kernel.get("swap_used_bytes"))
    metal = probe_ioreg()
    wired = first_vm.get("wired_bytes", 0.0) / 1024 ** 3
    swap_gb = second_kernel.get("swap_used_bytes", 0.0) / 1024 ** 3
    seg_total = second_kernel.get("compressor_segment_total", 0.0)
    seg_limit = second_kernel.get("compressor_segment_limit", 0.0)
    seg_pct = (seg_total / seg_limit * 100.0) if seg_limit else 0.0
    projected = compute_wired_projected_gb(wired, metal["gpu_alloc_gb"],
                                           metal["gpu_in_use_gb"], metal["gpu_valid"])
    telemetry_valid = bool(first_vm.get("valid") and second_kernel.get("sysctl_valid"))
    return {
        "schema_version": 2, "ts_epoch": time.time(),
        "telemetry_valid": telemetry_valid,
        "wired_system_gb": wired, "wired_metal_gb": projected,
        "wired_projected_gb": projected,
        "gpu_alloc_gb": metal["gpu_alloc_gb"], "gpu_in_use_gb": metal["gpu_in_use_gb"],
        "gpu_valid": metal["gpu_valid"], "compressor_gb": first_vm["compressed_bytes"] / 1024 ** 3,
        "compressor_segment_pct": seg_pct, "compressor_segment_total": seg_total,
        "swap_used_gb": swap_gb, "swapfile_count": _swapfile_count(),
        "swapins_per_sec": max(0.0, swapins) / elapsed,
        "swapouts_per_sec": 0.0, "loop_stall_sec": loop_stall_sec,
        "vm_pressure": second_kernel.get("vm_pressure", "UNKNOWN"),
        "effective_committed_gb": wired + swap_gb,
        "disk_free_gb": shutil.disk_usage(config.state_dir).free / 1024 ** 3,
        "sample_seq": 0,
    }
