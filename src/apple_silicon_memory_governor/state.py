"""Durable state, leases, history, and crash-safe publication."""
from __future__ import annotations

import fcntl
import json
import os
import tempfile
import time
from pathlib import Path
from typing import Any, Optional

from .config import GovernorConfig


def _fsync_directory(directory: Path) -> None:
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def atomic_write_json(path: Path, data: Any, lock_path: Optional[Path] = None,
                      lock_timeout: float = 2.0) -> bool:
    """Atomically publish JSON: flock, temp file, fsync, rename, fsync dir.

    The advisory lock is a kernel ``flock`` on a sidecar file, so a writer
    that crashes can never leave a stale lock behind. Returns ``False`` (and
    leaves the previous file untouched) on any failure.
    """
    path = Path(path)
    lock_file = Path(lock_path or path.with_suffix(path.suffix + ".lock"))
    temporary: Optional[Path] = None
    lock_fd: Optional[int] = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(data, sort_keys=True, indent=2, allow_nan=False).encode("utf-8")
        lock_fd = os.open(lock_file, os.O_CREAT | os.O_RDWR, 0o600)
        deadline = time.monotonic() + max(0.0, lock_timeout)
        while True:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    return False
                time.sleep(0.02)
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.",
                                         suffix=f".{os.getpid()}.tmp", delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        temporary = None
        _fsync_directory(path.parent)
        return True
    except (OSError, TypeError, ValueError):
        return False
    finally:
        if temporary is not None:
            try:
                temporary.unlink()
            except OSError:
                pass
        if lock_fd is not None:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            except OSError:
                pass
            os.close(lock_fd)


def publish_live_memory(telemetry: dict[str, Any], cfg: GovernorConfig,
                        extra: Optional[dict[str, Any]] = None) -> bool:
    """Write the schema-v2 live memory document."""
    document = dict(telemetry)
    if extra:
        document.update(extra)
    document.setdefault("schema_version", 2)
    return atomic_write_json(cfg.path("live_memory.json"), document)


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None


def load_paused_state(cfg: GovernorConfig, recover_on_corrupt: bool = False) -> dict[int, dict[str, Any]]:
    """Load pause records and upgrade legacy PID-to-timestamp mappings.

    A corrupt file is moved aside (never deleted) so it can be inspected and
    so the next write starts clean. A file that cannot be opened raises
    ``OSError``: going on without it would strand the workers listed there.
    ``recover_on_corrupt`` is accepted for backwards compatibility and has no
    effect.
    """
    path = cfg.path("paused_state.json")
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except ValueError:
        loaded = None
    if not isinstance(loaded, dict):
        try:
            os.replace(path, path.with_name(f"{path.name}.corrupt-{int(time.time())}"))
        except OSError:
            pass
        return {}
    result: dict[int, dict[str, Any]] = {}
    for key, value in loaded.items():
        try:
            pid = int(key)
        except (TypeError, ValueError):
            continue
        if isinstance(value, (int, float)):
            result[pid] = {"pid": pid, "paused_at": float(value), "reason": "legacy",
                           "group_stopped": False}
        elif isinstance(value, dict):
            record = dict(value)
            record.setdefault("pid", pid)
            record.setdefault("group_stopped", False)
            result[pid] = record
    return result


def save_paused_state(cfg: GovernorConfig, paused: dict[int, dict[str, Any]]) -> bool:
    """Persist only structurally valid pause records."""
    clean = {}
    for pid, record in paused.items():
        try:
            key = str(int(pid))
        except (TypeError, ValueError):
            continue
        if isinstance(record, dict):
            clean[key] = record
    return atomic_write_json(cfg.path("paused_state.json"), clean)


def load_autotune(cfg: GovernorConfig) -> dict[str, Any]:
    """Load bounded adaptive counters."""
    default = {"pause_seg_pct": cfg.pause_seg_pct, "pause_swap_gb": cfg.pause_swap_gb,
               "peak_seg_pct_seen": 0.0, "peak_swap_gb_seen": 0.0,
               "stage1_pauses_total": 0, "stage1_resumes_total": 0,
               "stage2_kills_total": 0, "autotune_adjustments": []}
    loaded = _read_json(cfg.path("autotune.json"))
    if isinstance(loaded, dict):
        default.update(loaded)
    # 54-65 GB around a 62 GB pause line on the 128 GB reference machine.
    low, high = cfg.pause_swap_gb * 54.0 / 62.0, cfg.pause_swap_gb * 65.0 / 62.0
    default["pause_seg_pct"] = min(85.0, max(76.0, float(default["pause_seg_pct"])))
    default["pause_swap_gb"] = round(min(high, max(low, float(default["pause_swap_gb"]))), 2)
    return default


def save_autotune(cfg: GovernorConfig, data: dict[str, Any]) -> bool:
    """Persist adaptive state with a bounded adjustment journal."""
    data = dict(data)
    data["autotune_adjustments"] = list(data.get("autotune_adjustments", []))[-25:]
    return atomic_write_json(cfg.path("autotune.json"), data)


def append_history(cfg: GovernorConfig, telemetry: dict[str, Any], event: str = "") -> bool:
    """Append a compact flight-recorder row and rotate oversized logs."""
    path = cfg.path("telemetry-history.jsonl")
    cfg.ensure_state_dir()
    try:
        if path.exists() and path.stat().st_size > 15 * 1024 * 1024:
            os.replace(path, path.with_suffix(".jsonl.1"))
        row = {"ts": telemetry.get("ts_epoch"), "zone": telemetry.get("pressure_zone"),
               "wired_gb": telemetry.get("wired_projected_gb"),
               "swap_gb": telemetry.get("swap_used_gb"),
               "seg_pct": telemetry.get("compressor_segment_pct"),
               "stall_s": telemetry.get("loop_stall_sec"),
               "swapins_per_sec": telemetry.get("swapins_per_sec"),
               "vm_pressure_level": telemetry.get("vm_pressure_level")}
        if event:
            row["event"] = event
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, sort_keys=True) + "\n")
        return True
    except OSError:
        return False


def read_active_leases(cfg: GovernorConfig) -> dict[str, Any]:
    """Read alive governed-run leases and sum reserved memory."""
    leases = []
    reserved = 0.0
    for path in cfg.state_dir.glob("lease-*.json"):
        record = _read_json(path)
        if not isinstance(record, dict):
            continue
        try:
            pid = int(record["pid"])
            need = float(record.get("need_gb", 0.0))
            os.kill(pid, 0)
        except (KeyError, TypeError, ValueError, OSError):
            continue
        reserved += max(0.0, need)
        leases.append(record)
    return {"leases": leases, "reserved_inflight_gb": reserved}
