"""Fault-isolated process discovery and signalling."""
from __future__ import annotations

import os
import signal
import subprocess
import time
from typing import Any, Callable, Optional

from .config import GovernorConfig
from .state import load_paused_state, save_paused_state


def _ps(args: list[str]) -> bytes:
    try:
        result = subprocess.run(["ps"] + args, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, timeout=2.0,
                                env={**os.environ, "LC_ALL": "C"}, check=False)
        return bytes(result.stdout)
    except (OSError, subprocess.SubprocessError):
        return b""


def pid_alive(pid: int) -> bool:
    """Return whether a PID exists."""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def verified_lstart(pid: int, expected: str) -> Optional[bool]:
    """Verify process identity, using stopped-state fallback for empty expected."""
    if not expected:
        state_raw = _ps(["-p", str(pid), "-o", "state="])
        state = state_raw.decode("utf-8", "replace").strip()
        if state:
            return state.startswith("T")
    raw = _ps(["-p", str(pid), "-o", "lstart="])
    state = raw.decode("utf-8", "replace").strip()
    if not state:
        return None
    return state == expected.strip()


def _process_rows() -> list[dict[str, Any]]:
    """Read ps with a delimiter-safe command and arguments."""
    raw = _ps(["-axo", "pid=,ppid=,pgid=,rss=,etime=,lstart=,comm="])
    rows = []
    for line in raw.decode("utf-8", "replace").splitlines():
        parts = line.strip().split(None, 6)
        if len(parts) < 7:
            continue
        try:
            rows.append({"pid": int(parts[0]), "ppid": int(parts[1]), "pgid": int(parts[2]),
                         "rss_gb": int(parts[3]) / 1024 ** 2, "elapsed": parts[4],
                         "start_time": parts[5], "comm": parts[6]})
        except ValueError:
            continue
    return rows


def is_protected(pid: int, cfg: GovernorConfig) -> bool:
    """Fail safe when ps is empty and protect configured names/arguments."""
    raw = _ps(["-p", str(pid), "-o", "comm=,args="])
    decoded = raw.decode("utf-8", "replace").strip()
    if not decoded:
        return True
    lower = decoded.lower()
    basename = os.path.basename(decoded.split()[0]).lower()
    return basename in {item.lower() for item in cfg.protected_basenames} or any(
        item.lower() in lower for item in cfg.protected_arg_substrings
    )


def is_safe_group(pid: int, pgid: int, cfg: GovernorConfig) -> bool:
    """Inspect every group member, including a singleton group."""
    rows = _process_rows()
    members = [row for row in rows if row["pgid"] == pgid]
    if not members:
        return False
    return all(not is_protected(int(row["pid"]), cfg) for row in members)


def find_batch_workers(cfg: GovernorConfig) -> list[dict[str, Any]]:
    """Rank live lease workers first, then memory-heavy process groups."""
    rows = _process_rows()
    candidates = [row for row in rows if row["rss_gb"] >= 4.0 and
                  row["pid"] != os.getpid() and not is_protected(row["pid"], cfg)]
    candidates.sort(key=lambda row: (-row["rss_gb"], row["pid"]))
    return candidates


def pause_worker(worker: dict[str, Any], cfg: GovernorConfig,
                 reason: str = "pressure") -> Optional[dict[str, Any]]:
    """Stop a process group after safety and identity checks."""
    pid, pgid = int(worker["pid"]), int(worker.get("pgid", worker["pid"]))
    if is_protected(pid, cfg) or not is_safe_group(pid, pgid, cfg):
        return None
    try:
        os.killpg(pgid, signal.SIGSTOP)
    except OSError:
        return None
    return {"pid": pid, "pgid": pgid, "start_time": worker.get("start_time", ""),
            "paused_at": time.time(), "reason": reason, "group_stopped": True}


def resume_one(pid: int, record: dict[str, Any], cfg: GovernorConfig) -> bool:
    """Resume the whole group when the persisted record says it was stopped."""
    if verified_lstart(pid, str(record.get("start_time", ""))) is False:
        return False
    target = int(record.get("pgid", pid)) if record.get("group_stopped") else pid
    try:
        if record.get("group_stopped"):
            os.killpg(target, signal.SIGCONT)
        else:
            os.kill(pid, signal.SIGCONT)
        return True
    except OSError:
        return False


def terminate_worker(worker: dict[str, Any], cfg: GovernorConfig,
                     reason: str = "red-pressure") -> bool:
    """Escalate SIGCONT, SIGTERM, then SIGKILL with a ten-second poll."""
    pid, pgid = int(worker["pid"]), int(worker.get("pgid", worker["pid"]))
    if is_protected(pid, cfg) or not is_safe_group(pid, pgid, cfg):
        return False
    try:
        os.killpg(pgid, signal.SIGCONT)
        os.killpg(pgid, signal.SIGTERM)
    except OSError:
        return False
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        if not pid_alive(pid):
            return True
        time.sleep(0.2)
    try:
        os.killpg(pgid, signal.SIGKILL)
        return True
    except OSError:
        return False


def resume_all_paused(cfg: GovernorConfig) -> int:
    """Resume all persisted workers and write back only remaining records."""
    paused = load_paused_state(cfg)
    remaining = {}
    count = 0
    for pid, record in paused.items():
        if resume_one(pid, record, cfg):
            count += 1
        else:
            remaining[pid] = record
    save_paused_state(cfg, remaining)
    return count


def recover_stopped_workers(cfg: GovernorConfig) -> int:
    """Alias used during startup recovery."""
    return resume_all_paused(cfg)


def install_fail_open_handlers(cleanup: Callable[[], None]) -> None:
    """Install handlers that always attempt cleanup before exiting."""
    def handler(signum: int, _frame: Any) -> None:
        try:
            cleanup()
        finally:
            raise SystemExit(128 + signum)
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP, signal.SIGQUIT):
        signal.signal(sig, handler)


def guard_step(cfg: GovernorConfig, metrics: dict[str, Any], controller: Any,
               paused: Optional[dict[int, dict[str, Any]]] = None,
               dry_run: bool = True) -> dict[str, Any]:
    """Execute one fault-isolated guard step, with optional real signals."""
    state = paused if paused is not None else load_paused_state(cfg)
    try:
        decision = controller.step(metrics, cfg)
    except Exception:
        controller.errors += 1
        controller.guard_degraded = controller.errors >= 5
        return {"error": True, "guard_degraded": controller.guard_degraded}
    result = dict(decision)
    workers = find_batch_workers(cfg) if decision.get("pause") or decision.get("kill") else []
    if decision.get("pause") and workers:
        worker = workers[0]
        if not dry_run:
            record = pause_worker(worker, cfg)
            if record:
                state[int(worker["pid"])] = record
                save_paused_state(cfg, state)
        result["paused_pid"] = worker["pid"]
        controller.note_pause()
    if decision.get("kill") and workers:
        worker = workers[0]
        if not dry_run:
            terminate_worker(worker, cfg)
        result["killed_pid"] = worker["pid"]
        controller.note_kill()
    if decision.get("resume"):
        result["resumed"] = resume_all_paused(cfg) if not dry_run else 0
    return result
