"""Fault-isolated process discovery and signalling.

Safety rules enforced here:

* A pause record is durably written *before* ``SIGSTOP`` is sent. If the
  write fails, no signal is sent.
* A record is only ever removed once the process was resumed, is gone, or
  its PID now belongs to a different process.
* Process identity is the full ``lstart`` timestamp (five whitespace
  separated tokens under ``LC_ALL=C``) in UTC, compared whitespace-normalised.
"""
from __future__ import annotations

import fcntl
import os
import signal
import subprocess
import time
from functools import partial
from typing import Any, Callable, Iterable, Optional

from .config import GovernorConfig
from .policy import evaluate_zone
from .probes import process_footprint_gb
from .state import load_paused_state, read_active_leases, save_paused_state

#: ``ps -o lstart=`` always prints five tokens under ``LC_ALL=C``,
#: for example ``Sun Dec 13 01:27:04 2026`` (day of month may be padded).
LSTART_TOKENS = 5
#: No answer within this time counts as "unknown", which never stops anything.
PS_TIMEOUT_SEC = 2.0
_PS_COLUMNS = "pid=,ppid=,pgid=,uid=,state=,rss=,etime=,lstart=,comm="
_PS_LEADING_FIELDS = 7  # pid ppid pgid uid state rss etime

RESUMED = "resumed"
GONE = "gone"
RETRY = "retry"

#: Writes the pause records and returns True once they are on disk.
Save = Callable[[dict[int, dict[str, Any]]], bool]


def _ps(args: list[str], local_time: bool = False) -> bytes:
    """Run ``ps``. Times are UTC unless ``local_time`` is set.

    In local time every process would look like a stranger after a change of
    time zone, or from a shell that has its own ``TZ``.
    """
    env = {**os.environ, "LC_ALL": "C"}
    if not local_time:
        env["TZ"] = "UTC0"
    try:
        result = subprocess.run(["ps"] + args, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, timeout=PS_TIMEOUT_SEC,
                                env=env, check=False)
        return bytes(result.stdout)
    except (OSError, subprocess.SubprocessError):
        return b""


def normalize_lstart(value: Any) -> str:
    """Collapse whitespace so ``Dec  6`` and ``Dec 6`` compare equal."""
    return " ".join(str(value or "").split())


def pid_alive(pid: int) -> bool:
    """Return whether a PID exists (a PID we may not signal still exists)."""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


def process_state(pid: int) -> str:
    """Return the ``ps`` state letters, or an empty string."""
    return _ps(["-p", str(pid), "-o", "state="]).decode("utf-8", "replace").strip()


def process_start_time(pid: int, local_time: bool = False) -> str:
    """Return the normalised ``lstart`` of a process, or an empty string."""
    return normalize_lstart(
        _ps(["-p", str(pid), "-o", "lstart="], local_time).decode("utf-8", "replace"))


def start_time_for_record(pid: int, attempts: int = 5) -> str:
    """Start time of a live process to write into a lease.

    ``ps`` can miss its time limit on a busy machine. A lease without a start
    time never marks a worker, so it is worth asking again.
    """
    for _ in range(attempts):
        started = process_start_time(pid)
        if started or not pid_alive(pid):
            return started
    return ""


def _has_exited(pid: int) -> bool:
    """True once the process is gone or is only an unreaped zombie."""
    return not pid_alive(pid) or process_state(pid).startswith("Z")


def verified_lstart(pid: int, expected: str) -> Optional[bool]:
    """Tri-state identity check.

    ``True``: the PID is the process we recorded. ``False``: the process is
    gone or the PID was reused. ``None``: ``ps`` gave no answer (transient).
    Legacy records without a start time fall back to "is it stopped?".
    """
    if not pid_alive(pid):
        return False
    wanted = normalize_lstart(expected)
    if not wanted:
        state = process_state(pid)
        if not state:
            return None
        return state.startswith("T")
    wanted_tokens = wanted.split()
    # Up to 0.1.1 records held local time, and those of 0.1.0 only the first
    # token of it. A prefix match keeps the workers behind them resumable.
    for local_time in (False, True):
        current = process_start_time(pid, local_time).split()
        if not current:
            return None
        if current[:len(wanted_tokens)] == wanted_tokens:
            return True
    return False


def parse_process_line(line: str) -> Optional[dict[str, Any]]:
    """Parse one ``ps -o pid=,ppid=,pgid=,uid=,state=,rss=,etime=,lstart=,comm=`` row.

    ``lstart`` spans five tokens and ``comm`` may itself contain spaces, so
    the row is split into the seven leading fields, five ``lstart`` tokens,
    and the untouched remainder.
    """
    parts = line.strip().split(None, _PS_LEADING_FIELDS + LSTART_TOKENS)
    if len(parts) < _PS_LEADING_FIELDS + LSTART_TOKENS + 1:
        return None
    try:
        return {
            "pid": int(parts[0]), "ppid": int(parts[1]), "pgid": int(parts[2]),
            "uid": int(parts[3]), "state": parts[4],
            "is_stopped": parts[4].startswith("T"),
            "rss_gb": int(parts[5]) / 1024 ** 2, "elapsed": parts[6],
            "start_time": " ".join(parts[_PS_LEADING_FIELDS:_PS_LEADING_FIELDS + LSTART_TOKENS]),
            "comm": parts[_PS_LEADING_FIELDS + LSTART_TOKENS].strip(),
        }
    except ValueError:
        return None


def _process_rows() -> list[dict[str, Any]]:
    """Snapshot the process table."""
    raw = _ps(["-axo", _PS_COLUMNS])
    rows = []
    for line in raw.decode("utf-8", "replace").splitlines():
        row = parse_process_line(line)
        if row is not None:
            rows.append(row)
    return rows


def is_protected(pid: int, cfg: GovernorConfig) -> bool:
    """Protect configured names and arguments, and whatever ``ps`` is silent about."""
    comm = _ps(["-p", str(pid), "-o", "comm="]).decode("utf-8", "replace").strip()
    if not comm:
        return True
    name = os.path.basename(comm).lower()
    # A login shell, which is what most terminals start, shows up as "-zsh".
    if {name, name.lstrip("-")} & {item.lower() for item in cfg.protected_basenames}:
        return True
    if not cfg.protected_arg_substrings:
        return False
    args = _ps(["-p", str(pid), "-o", "args="]).decode("utf-8", "replace").strip().lower()
    return not args or any(item.lower() in args for item in cfg.protected_arg_substrings)


def is_safe_group(pid: int, pgid: int, cfg: GovernorConfig) -> bool:
    """A group may be signalled only if every member is unprotected."""
    if pgid <= 1 or pgid == os.getpgrp():
        return False
    members = [row for row in _process_rows() if row["pgid"] == pgid]
    if not members or pid not in {row["pid"] for row in members}:
        return False
    return all(not is_protected(int(row["pid"]), cfg) for row in members)


def _lease_owner(lease: dict[str, Any], rows: dict[int, dict[str, Any]]) -> Optional[dict[str, Any]]:
    """Return the snapshot row of the process that holds a lease.

    A ``governed-run`` that was killed leaves its lease file behind, and its
    PID may since belong to something else, so the start time must match.
    """
    try:
        row = rows.get(int(lease["pid"]))
    except (KeyError, TypeError, ValueError):
        return None
    started = normalize_lstart(lease.get("start_time", ""))
    return row if row is not None and started and row["start_time"] == started else None


def _number(value: Any) -> float:
    """A number from a pause record, or 0 if there is none."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _used_gb(row: dict[str, Any]) -> float:
    footprint = process_footprint_gb(row["pid"])
    return row["rss_gb"] if footprint is None else footprint


def outstanding_reservations(cfg: GovernorConfig) -> float:
    """GB promised to governed jobs that they have not taken up yet.

    What a running job already occupies shows up in the memory telemetry;
    only the rest of its request still has to be kept free.
    """
    leases = read_active_leases(cfg)["leases"]
    if not leases:
        return 0.0
    rows = {row["pid"]: row for row in _process_rows()}
    total = 0.0
    for lease in leases:
        need = max(0.0, float(lease.get("need_gb", 0.0)))
        if not rows:  # ps gave no answer: keep the whole request reserved
            total += need
            continue
        owner = _lease_owner(lease, rows)
        if owner is None and normalize_lstart(lease.get("start_time", "")):
            continue  # the PID belongs to someone else now
        if owner is not None and lease.get("role") == "running":
            used = sum(_used_gb(row) for row in rows.values() if row["pgid"] == owner["pgid"])
            need = max(0.0, need - used)
        total += need
    return total


def find_batch_workers(cfg: GovernorConfig, exclude: Iterable[int] = (),
                       include_stopped: bool = False,
                       paused: Optional[dict[int, dict[str, Any]]] = None) -> list[dict[str, Any]]:
    """Rank governed jobs first, then memory-heavy processes.

    A job started through a shell script has a protected shell at its head, so
    the large processes in its group come right after the leaseholders. A
    worker recorded in ``paused`` remains one however small it has become, and
    ranks by the size it had when it was paused if that was larger: what a
    stopped process holds is soon compressed or swapped out.
    """
    skip = {int(pid) for pid in exclude} | {1, os.getpid(), os.getppid()}
    paused = paused or {}
    rows = _process_rows()
    by_pid = {row["pid"]: row for row in rows}
    lease_pids, lease_groups = set(), set()
    for lease in read_active_leases(cfg)["leases"]:
        owner = _lease_owner(lease, by_pid) if lease.get("role") == "running" else None
        if owner is not None:
            lease_pids.add(owner["pid"])
            lease_groups.add(owner["pgid"])
    uid = os.getuid()
    candidates = []
    for row in rows:
        pid = row["pid"]
        if pid in skip or row["uid"] != uid:
            continue
        if row["is_stopped"] and not include_stopped:
            continue
        record = paused.get(pid)
        if record is not None and normalize_lstart(record.get("start_time", "")) != row["start_time"]:
            record = None  # the PID belongs to someone else now
        if pid not in lease_pids and record is None and row["rss_gb"] < cfg.min_worker_rss_gb:
            continue
        if is_protected(pid, cfg):
            continue
        size = max(row["rss_gb"], _number(record.get("rss_gb")) if record is not None else 0.0)
        candidates.append({**row, "rank_gb": size, "leased": row["pgid"] in lease_groups,
                           "preferred_kill": record is not None and bool(record.get("preferred_kill"))})
    candidates.sort(key=lambda row: (row["pid"] not in lease_pids, not row["leased"],
                                     -row["rank_gb"], row["pid"]))
    return candidates


def pause_worker(worker: dict[str, Any], cfg: GovernorConfig,
                 paused: Optional[dict[int, dict[str, Any]]] = None,
                 reason: str = "pressure", save: Optional[Save] = None) -> Optional[dict[str, Any]]:
    """Write the pause record, then stop the process (group if safe).

    Returns the record on success and ``None`` when nothing was stopped.
    ``paused`` is the caller's in-memory state and is updated in place.
    """
    save = save or partial(save_paused_state, cfg)
    state = paused if paused is not None else load_paused_state(cfg)
    pid, pgid = int(worker["pid"]), int(worker.get("pgid", worker["pid"]))
    start_time = normalize_lstart(worker.get("start_time", ""))
    if not start_time or verified_lstart(pid, start_time) is not True:
        return None
    if is_protected(pid, cfg):
        return None
    group = is_safe_group(pid, pgid, cfg)
    record = {"pid": pid, "pgid": pgid, "start_time": start_time,
              "paused_at": time.time(), "reason": reason, "group_stopped": group,
              "rss_gb": round(_number(worker.get("rss_gb")), 3)}
    if not save({**state, pid: record}):
        return None
    if verified_lstart(pid, start_time) is not True:  # the write can take seconds
        save(state)
        return None
    # Known in memory before the signal as well: an exit handler can run right
    # after SIGSTOP, and it resumes only what it finds here.
    state[pid] = record
    try:
        if group:
            os.killpg(pgid, signal.SIGSTOP)
        else:
            os.kill(pid, signal.SIGSTOP)
    except OSError:
        state.pop(pid, None)
        save(state)
        return None
    return record


def resume_one(pid: int, record: dict[str, Any], cfg: GovernorConfig,
               fail_open: bool = False) -> str:
    """Send ``SIGCONT`` to a recorded worker.

    Returns ``RESUMED``, ``GONE`` (dead or PID reused: drop the record, no
    signal sent) or ``RETRY`` (keep the record and try again next tick).
    With ``fail_open`` an unknown identity is still resumed, because a stray
    ``SIGCONT`` is harmless while a stranded ``SIGSTOP`` is not.
    """
    try:
        pgid = int(record.get("pgid", 0) or 0)
    except (TypeError, ValueError):
        pgid = 0
    grouped = bool(record.get("group_stopped")) and pgid > 1 and pgid != os.getpgrp()
    identity = verified_lstart(pid, str(record.get("start_time", "")))
    if identity is False:
        # The worker is gone, but the rest of its group may still be stopped
        # and nothing else would ever wake it. While a group has members its
        # number is not handed out again. So the group is still ours, unless
        # that very number now belongs to a new process.
        if grouped and not (pid == pgid and pid_alive(pid)):
            try:
                os.killpg(pgid, signal.SIGCONT)
                return RESUMED
            except ProcessLookupError:
                return GONE
            except OSError:
                return RETRY
        return GONE
    if identity is None and not fail_open:
        return RETRY
    if grouped:
        try:
            os.killpg(pgid, signal.SIGCONT)
            return RESUMED
        except OSError:
            pass  # fall through to the single process
    try:
        os.kill(pid, signal.SIGCONT)
        return RESUMED
    except ProcessLookupError:
        return GONE
    except OSError:
        return RETRY


def terminate_worker(worker: dict[str, Any], cfg: GovernorConfig,
                     reason: str = "red-pressure") -> bool:
    """Escalate SIGCONT, SIGTERM, then SIGKILL after a bounded grace period.

    The start time is checked before the first signal and again before
    ``SIGKILL``: a PID can be reused while the snapshot is being ranked.
    Returns whether ``SIGTERM`` was sent, or the worker was gone by then.
    """
    pid, pgid = int(worker["pid"]), int(worker.get("pgid", worker["pid"]))
    start_time = normalize_lstart(worker.get("start_time", ""))
    if not start_time or verified_lstart(pid, start_time) is not True:
        return False
    if is_protected(pid, cfg):
        return False
    group = is_safe_group(pid, pgid, cfg)

    def send(signum: int) -> None:
        if group:
            os.killpg(pgid, signum)
        else:
            os.kill(pid, signum)

    try:
        send(signal.SIGCONT)
        send(signal.SIGTERM)
    except ProcessLookupError:
        return True
    except OSError:
        return False
    deadline = time.monotonic() + max(0.0, cfg.term_grace_sec)
    while time.monotonic() < deadline:
        if _has_exited(pid):
            return True
        time.sleep(0.1)
    if verified_lstart(pid, start_time) is True:  # else gone, or not provably ours
        try:
            send(signal.SIGKILL)
        except OSError:
            pass
    return True


def resume_all_paused(cfg: GovernorConfig,
                      paused: Optional[dict[int, dict[str, Any]]] = None,
                      fail_open: bool = True, save: bool = True) -> int:
    """Resume every recorded worker; keep only records that need a retry.

    ``save=False`` only sends the signals and leaves the record file alone.
    """
    state = paused if paused is not None else load_paused_state(cfg)
    count = 0
    for pid, record in list(state.items()):
        outcome = resume_one(int(pid), record, cfg, fail_open=fail_open)
        if outcome == RESUMED:
            count += 1
        if outcome != RETRY:
            state.pop(pid, None)
    if save:
        save_paused_state(cfg, state)
    return count


def recover_stopped_workers(cfg: GovernorConfig) -> int:
    """Startup reconciliation: resume whatever a previous guard left stopped."""
    return resume_all_paused(cfg, fail_open=True)


def acquire_guard_lock(cfg: GovernorConfig) -> Optional[int]:
    """Let one ``guard --apply`` own a state directory.

    Two guards would overwrite each other's pause records, and a worker whose
    record is lost stays stopped. Returns an open descriptor to keep for the
    lifetime of the guard (the kernel drops the lock if it dies), or ``None``.
    """
    cfg.ensure_state_dir()
    fd = os.open(cfg.path("guard.lock"), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd
    except OSError:
        os.close(fd)
        return None


def install_fail_open_handlers(cleanup: Callable[[], Any]) -> None:
    """Install handlers that always attempt cleanup before exiting."""
    def handler(signum: int, _frame: Any) -> None:
        try:
            cleanup()
        finally:
            raise SystemExit(128 + signum)
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP, signal.SIGQUIT):
        try:
            signal.signal(sig, handler)
        except (ValueError, OSError):
            pass


def _paused_at(record: dict[str, Any]) -> float:
    return _number(record.get("paused_at"))


def _guard_actions(cfg: GovernorConfig, metrics: dict[str, Any], controller: Any,
                   state: dict[int, dict[str, Any]], dry_run: bool,
                   wall_now: float, save: Save) -> dict[str, Any]:
    result: dict[str, Any] = {}
    zone_now = evaluate_zone(metrics, cfg)
    resumed: list[int] = []

    # Bounded pause: runs even during a telemetry blackout. Under RED the
    # worker stays stopped and becomes the preferred kill candidate instead.
    # A pause that seems to lie in the future means the clock was set back.
    for pid, record in sorted(state.items(), key=lambda item: _paused_at(item[1])):
        if 0 <= wall_now - _paused_at(record) < cfg.max_pause_sec:
            continue
        if zone_now == "RED_KILL":
            record["preferred_kill"] = True
            continue
        if dry_run:
            continue
        outcome = resume_one(pid, record, cfg, fail_open=True)
        if outcome == RESUMED:
            resumed.append(pid)
            controller.note_resume()
        if outcome != RETRY:
            state.pop(pid, None)

    decision = controller.step(metrics, cfg, paused_count=len(state))
    result.update(decision)

    if decision.get("kill"):
        workers = find_batch_workers(cfg, include_stopped=True, paused=state)
        workers.sort(key=lambda row: not row.get("preferred_kill"))
        if workers:
            victim = workers[0]
            if dry_run:
                result["would_kill_pid"] = victim["pid"]
                controller.note_kill()
            elif terminate_worker(victim, cfg):
                result["killed_pid"] = victim["pid"]
                controller.note_kill()
                # If only the worker was signalled, the rest of the group it
                # was paused with is still stopped.
                record = state.get(victim["pid"])
                if record is not None and resume_one(victim["pid"], record, cfg, fail_open=True) != RETRY:
                    state.pop(victim["pid"], None)
    elif decision.get("pause"):
        workers = find_batch_workers(cfg, exclude=state.keys())
        if workers:
            victim = workers[0]
            seg = float(metrics.get("compressor_segment_pct", 0.0))
            swap = float(metrics.get("swap_used_gb", 0.0))
            if dry_run:
                result["would_pause_pid"] = victim["pid"]
                controller.note_pause(seg=seg, swap=swap)
            elif pause_worker(victim, cfg, state, save=save) is not None:
                result["paused_pid"] = victim["pid"]
                controller.note_pause(seg=seg, swap=swap)
            else:
                controller.records_outdated = True  # its record may still get to the disk

    if decision.get("resume") and state and not dry_run:
        # One worker per tick, oldest pause first, so pressure can be re-read
        # before the next one is released.
        pid, record = sorted(state.items(), key=lambda item: _paused_at(item[1]))[0]
        outcome = resume_one(pid, record, cfg)
        if outcome == RESUMED:
            resumed.append(pid)
            controller.note_resume()
        if outcome != RETRY:
            state.pop(pid, None)

    result["resumed_pids"] = resumed
    result["resumed"] = len(resumed)
    result["paused_pids"] = sorted(state)
    return result


def guard_step(cfg: GovernorConfig, metrics: dict[str, Any], controller: Any,
               paused: Optional[dict[int, dict[str, Any]]] = None,
               dry_run: bool = True, now: Optional[float] = None,
               save: Optional[Save] = None) -> dict[str, Any]:
    """Execute one fault-isolated guard step, with optional real signals.

    ``paused`` is the live in-memory pause state (mutated in place). Five
    consecutive failing steps mark the guard degraded and resume everything.
    ``save`` replaces ``save_paused_state``.
    """
    save = save or partial(save_paused_state, cfg)
    state = paused if paused is not None else load_paused_state(cfg)
    recorded = set(state)
    wall_now = time.time() if now is None else now
    try:
        result = _guard_actions(cfg, metrics, controller, state, dry_run, wall_now, save)
        controller.errors = 0
        controller.guard_degraded = False
    except Exception as exc:  # fail open: a broken guard must not strand workers
        controller.errors += 1
        controller.guard_degraded = controller.errors >= 5
        result = {"error": True, "error_type": type(exc).__name__,
                  "guard_degraded": controller.guard_degraded}
        if controller.guard_degraded and not dry_run:
            result["resumed"] = resume_all_paused(cfg, state, fail_open=True, save=False)
    # Old records go after all signals are out, because the disk can be slow. One
    # that stays behind does no harm: its worker is told once more to go on.
    if recorded - set(state):
        controller.records_outdated = True
    if controller.records_outdated:
        controller.records_outdated = not save(state)
    return result
