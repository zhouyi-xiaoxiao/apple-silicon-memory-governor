"""Portable, defensive macOS memory and Metal telemetry probes."""
from __future__ import annotations

import ctypes
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Mapping, Optional

from .config import GovernorConfig

_IOREG_CACHE: dict[str, float] = {"ts": 0.0, "alloc": 0.0, "inuse": 0.0, "charged_gb": 0.0}
_SWAP_COUNTERS: dict[str, float] = {}
_PAGE_RE = re.compile(r"^([^:]+):\s*([0-9]+)", re.MULTILINE)
_ALLOC_RE = re.compile(r"\"?Alloc system memory\"?\s*=\s*([0-9]+)")
_IN_USE_RE = re.compile(r"\"?In use system memory\"?\s*=\s*([0-9]+)")
_GPU_CLIENT_RE = re.compile(r'"IOUserClientCreator" = "pid ([0-9]+),')

#: Swap files live on their own APFS volume; older layouts used the second path.
SWAP_DIRECTORIES = (Path("/System/Volumes/VM"), Path("/private/var/vm"))
GIB = 1024 ** 3

# Each value may have several names: the dotted compressor names are what
# macOS 26.6 and 27.2.1 answer to, the underscore names are the ones in Apple's published
# XNU source. The published source has no counter for segments in use.
_SYSCTL_NAMES: dict[str, tuple[str, ...]] = {
    "swapusage": ("vm.swapusage",),
    "segment_total": ("vm.compressor.segment.total",),
    "segment_limit": ("vm.compressor.segment.limit", "vm.compressor_segment_limit"),
    "segment_bad": ("vm.compressor.segment.bad",),
    "pages": ("vm.compressor.pages_compressed", "vm.compressor_segment_pages_compressed"),
    "pages_limit": ("vm.compressor.pages_compressed_limit",
                    "vm.compressor_segment_pages_compressed_limit"),
    "user_wire_limit": ("vm.user_wire_limit",),
    "iogpu_wired_limit_mb": ("iogpu.wired_limit_mb",),
    "pressure_level": ("kern.memorystatus_vm_pressure_level",),
}


def run_bytes(cmd: list[str], timeout: float = 2.0,
              env: Optional[Mapping[str, str]] = None) -> bytes:
    """Run a probe and return bytes, turning all OS failures into empty data."""
    merged = os.environ.copy()
    merged["LC_ALL"] = "C"  # decimal points, not commas, in vm.swapusage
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


def _number(text: Any, default: float = 0.0) -> float:
    try:
        return float(text)
    except (TypeError, ValueError):
        return default


def probe_vm_stat() -> dict[str, float]:
    """Parse vm_stat pages, compressor occupancy and swap counters."""
    decoded = run_bytes(["vm_stat"]).decode("utf-8", "replace")
    match = re.search(r"page size of (\d+) bytes", decoded)
    page_size = _number(match.group(1) if match else "4096", 4096)
    pages = {key.strip().strip('"').lower(): float(value)
             for key, value in _PAGE_RE.findall(decoded)}

    def size(name: str) -> float:
        return pages.get(name, 0.0) * page_size

    return {
        "page_size": page_size,
        "wired_bytes": size("pages wired down"),
        "active_bytes": size("pages active"),
        "inactive_bytes": size("pages inactive"),
        # Pageable memory that is not backed by a file. Unlike "active" it does
        # not include file cache, which the kernel can drop for free.
        "anonymous_bytes": size("anonymous pages") or size("pages active"),
        "compressed_bytes": size("pages occupied by compressor"),
        "free_bytes": size("pages free"),
        "purgeable_bytes": size("pages purgeable"),
        "swapins": pages.get("swapins", 0.0),
        "swapouts": pages.get("swapouts", 0.0),
        "valid": float("pages wired down" in pages),
    }


def _parse_swapusage(value: str) -> dict[str, float]:
    """Parse the human-readable vm.swapusage line."""
    matches = re.findall(r"(total|used|free)\s*=\s*([0-9.]+)([KMGTP]?)", value)
    multiplier = {"": 1.0, "K": 1024.0, "M": 1024 ** 2,
                  "G": 1024 ** 3, "T": 1024 ** 4, "P": 1024 ** 5}
    return {key: _number(number) * multiplier.get(unit, 1.0)
            for key, number, unit in matches}


def read_sysctls(timeout: float = 2.0) -> dict[str, str]:
    """Read all sysctls in one call, keyed by meaning.

    The output is matched by name: ``sysctl`` skips names it does not know, so
    matching by position would shift every following value on another macOS.
    """
    names = [name for group in _SYSCTL_NAMES.values() for name in group]
    raw = run_bytes(["sysctl"] + names, timeout=timeout).decode("utf-8", "replace")
    found: dict[str, str] = {}
    for line in raw.splitlines():
        name, separator, value = line.partition(":")
        if separator and value.strip():
            found[name.strip()] = value.strip()
    return {key: next((found[name] for name in group if name in found), "")
            for key, group in _SYSCTL_NAMES.items()}


def probe_kernel_sysctls(timeout: float = 2.0) -> dict[str, Any]:
    """Interpret swap, compressor and pressure sysctls."""
    values = read_sysctls(timeout)
    swap = _parse_swapusage(values["swapusage"])
    total, limit = _number(values["segment_total"]), _number(values["segment_limit"])
    pages, pages_limit = _number(values["pages"]), _number(values["pages_limit"])
    # The kernel stops accepting pages when either table is full. Segments are
    # the number the watermarks were set on; pages stand in where macOS does
    # not say how many segments are in use.
    if values["segment_total"] and limit > 0:
        source, percent = "segments", total / limit * 100.0
    elif values["pages"] and pages_limit > 0:
        source, percent = "pages", pages / pages_limit * 100.0
    else:
        source, percent = "none", 0.0
    level = int(_number(values["pressure_level"]))
    return {
        "swap_total_bytes": swap.get("total", 0.0),
        "swap_used_bytes": swap.get("used", 0.0),
        "swap_free_bytes": swap.get("free", 0.0),
        "compressor_segment_total": total,
        "compressor_segment_limit": limit,
        "compressor_segment_bad": _number(values["segment_bad"]),
        "compressor_segment_pct": percent,
        "compressor_pct_source": source,
        "compressor_pages": pages,
        "compressor_pages_limit": pages_limit,
        "user_wire_limit_bytes": _number(values["user_wire_limit"]),
        "iogpu_wired_limit_bytes": _number(values["iogpu_wired_limit_mb"]) * 1024 ** 2,
        "vm_pressure_level": level if level in (1, 2, 4) else 0,
        "vm_pressure": {1: "NORMAL", 2: "WARN", 4: "CRITICAL"}.get(level, "UNKNOWN"),
        "sysctl_valid": "used" in swap,
    }


def probe_ioreg() -> dict[str, Any]:
    """Read IOAccelerator allocation, retaining a 30-second last-good sample.

    ``gpu_charged_gb`` is what the processes that use the GPU are charged for.
    """
    raw = run_bytes(["ioreg", "-r", "-d", "2", "-l", "-w", "0", "-c", "IOAccelerator"])
    decoded = raw.decode("utf-8", "replace")
    allocated = [int(value) for value in _ALLOC_RE.findall(decoded)]
    in_use = [int(value) for value in _IN_USE_RE.findall(decoded)]
    now = time.monotonic()
    if allocated and in_use:
        clients = {int(pid) for pid in _GPU_CLIENT_RE.findall(decoded)}
        _IOREG_CACHE.update(ts=now, alloc=float(sum(allocated)), inuse=float(sum(in_use)),
                            charged_gb=sum(process_footprint_gb(pid) or 0.0 for pid in clients))
        valid = True
    else:
        valid = bool(_IOREG_CACHE["ts"]) and now - _IOREG_CACHE["ts"] <= 30.0
    alloc = _IOREG_CACHE["alloc"] if valid else 0.0
    inuse = _IOREG_CACHE["inuse"] if valid else 0.0
    return {
        "gpu_alloc_gb": alloc / GIB,
        "gpu_in_use_gb": inuse / GIB,
        "gpu_idle_gb": max(0.0, (alloc - inuse) / GIB),
        "gpu_charged_gb": _IOREG_CACHE["charged_gb"] if valid else 0.0,
        "gpu_valid": valid,
        "wired_metal_valid": valid,
        "gpu_sample_age_s": None if not _IOREG_CACHE["ts"] else now - _IOREG_CACHE["ts"],
    }


def compute_wired_projected_gb(wired: float, gpu_alloc: float,
                               gpu_in_use: float, gpu_valid: bool) -> float:
    """Apply the zero-double-count anti-skew projection formula."""
    if not gpu_valid:
        return max(wired, gpu_alloc)
    gpu_idle = max(0.0, gpu_alloc - gpu_in_use)
    return max(wired, gpu_alloc,
               min(wired + gpu_idle, max(wired, gpu_alloc + min(wired, 4.5))))


def process_footprint_gb(pid: int) -> Optional[float]:
    """Memory charged to one process of this user, or ``None`` if unknown.

    Unlike the resident size it includes compressed, swapped and GPU memory
    and leaves out mapped files, just like ``effective_committed_gb``.
    """
    usage = (ctypes.c_uint64 * 12)()  # struct rusage_info_v0: a 16-byte UUID and ten counters
    try:
        if ctypes.CDLL(None).proc_pid_rusage(pid, 0, ctypes.byref(usage)) != 0:
            return None
    except (AttributeError, OSError):  # not macOS
        return None
    return usage[9] / GIB  # ri_phys_footprint


def _swap_directory() -> Optional[Path]:
    for directory in SWAP_DIRECTORIES:
        try:
            if any(directory.glob("swapfile*")):
                return directory
        except OSError:
            continue
    return next((item for item in SWAP_DIRECTORIES if item.is_dir()), None)


def _swapfile_count() -> int:
    """Count swapfiles without failing on non-macOS systems."""
    directory = _swap_directory()
    try:
        return len(list(directory.glob("swapfile*"))) if directory else 0
    except OSError:
        return 0


def _disk_free_gb(fallback: Path) -> float:
    """Free space where swap files are created."""
    for candidate in (_swap_directory(), fallback, Path("/")):
        try:
            if candidate is not None:
                return shutil.disk_usage(candidate).free / GIB
        except OSError:
            continue
    return 0.0


def probe_available_swap_gb() -> Optional[float]:
    """Swap in use plus the room left to create more, or ``None`` if unknown.

    Read once at startup, so a busy machine gets more time than a guard tick.
    """
    kernel = probe_kernel_sysctls(timeout=10.0)
    if not kernel["sysctl_valid"] or _swap_directory() is None:
        return None
    return round(kernel["swap_used_bytes"] / GIB + _disk_free_gb(Path("/")), 2)


def _swap_rates(sample: Mapping[str, float], taken_at: float,
                previous: Mapping[str, float]) -> tuple[float, float]:
    """Pages per second read from and written to swap since ``previous``."""
    elapsed = taken_at - previous.get("ts", taken_at)
    if not sample.get("valid") or not 0.05 <= elapsed <= 60.0:
        return 0.0, 0.0
    return (max(0.0, sample["swapins"] - previous["swapins"]) / elapsed,
            max(0.0, sample["swapouts"] - previous["swapouts"]) / elapsed)


def read_vm_telemetry(sample_dt: float = 0.3, loop_stall_sec: float = 0.0,
                      cfg: Optional[GovernorConfig] = None) -> dict[str, Any]:
    """Collect schema-v2 telemetry.

    Swap rates compare two ``vm_stat`` counters: ``sample_dt`` apart, or, when
    it is 0, since the previous call in this process (the guard loop).
    """
    config = cfg or GovernorConfig.load()
    previous = dict(_SWAP_COUNTERS)
    if sample_dt > 0:
        early = probe_vm_stat()
        previous = {"ts": time.monotonic(), "swapins": early["swapins"],
                    "swapouts": early["swapouts"]} if early["valid"] else {}
        time.sleep(min(sample_dt, 1.0))
    memory = probe_vm_stat()
    taken_at = time.monotonic()
    swapins, swapouts = _swap_rates(memory, taken_at, previous)
    if memory["valid"]:
        _SWAP_COUNTERS.update(ts=taken_at, swapins=memory["swapins"], swapouts=memory["swapouts"])
    kernel = probe_kernel_sysctls()
    metal = probe_ioreg()
    wired = memory["wired_bytes"] / GIB
    anonymous = memory["anonymous_bytes"] / GIB
    compressor = memory["compressed_bytes"] / GIB
    swap_gb = kernel["swap_used_bytes"] / GIB
    projected = compute_wired_projected_gb(wired, metal["gpu_alloc_gb"],
                                           metal["gpu_in_use_gb"], metal["gpu_valid"])
    # Idle GPU memory that a process is charged for is in the anonymous or the
    # compressed pages. A model mapped from its file is charged to nobody: its
    # pages can be dropped now, but all have to come back when the model runs.
    idle_mapped = max(0.0, projected - wired - metal["gpu_charged_gb"])
    committed = wired + anonymous + compressor + swap_gb + idle_mapped
    return {
        "schema_version": 2, "ts_epoch": time.time(),
        "telemetry_valid": bool(memory["valid"] and kernel["sysctl_valid"]),
        "physical_memory_gb": config.physical_memory_gb,
        "wired_system_gb": wired, "wired_metal_gb": projected,
        "wired_projected_gb": projected, "anonymous_gb": anonymous,
        "gpu_alloc_gb": metal["gpu_alloc_gb"], "gpu_in_use_gb": metal["gpu_in_use_gb"],
        "gpu_idle_mapped_gb": idle_mapped,
        "gpu_valid": metal["gpu_valid"], "compressor_gb": compressor,
        "compressor_segment_pct": kernel["compressor_segment_pct"],
        "compressor_pct_source": kernel["compressor_pct_source"],
        "compressor_segment_total": kernel["compressor_segment_total"],
        "swap_used_gb": swap_gb, "swapfile_count": _swapfile_count(),
        "swapins_per_sec": swapins, "swapouts_per_sec": swapouts,
        "loop_stall_sec": loop_stall_sec,
        "vm_pressure": kernel["vm_pressure"],
        "vm_pressure_level": kernel["vm_pressure_level"],
        "effective_committed_gb": committed,
        "pool_cap_gb": config.effective_pool_gb,
        "headroom_gb": config.effective_pool_gb - committed,
        "disk_free_gb": _disk_free_gb(config.state_dir),
        "sample_seq": 0,
    }
