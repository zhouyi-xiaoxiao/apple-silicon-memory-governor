"""Admission wrapper for governed subprocesses."""
from __future__ import annotations

import argparse
import os
import signal
import subprocess
import sys
import time
from typing import Optional

from .admission import ON_TIMEOUT, REFUSE, Admission, admit
from .cli import (EXIT_INTERRUPTED, EXIT_USAGE, add_common_options, need_gb_argument,
                  seconds_argument)
from .config import ConfigError, GovernorConfig
from .signals import start_time_for_record
from .state import atomic_write_json

#: Exit code when the job was not started for lack of memory (EX_TEMPFAIL).
EXIT_REFUSED = 75


def inject_lean_mem_cap(command: list[str], max_mb: int) -> list[str]:
    """Insert a Lean memory cap only when the command has none."""
    for index, token in enumerate(command):
        if os.path.basename(token) == "lean":
            if any(item == "-M" or item.startswith("-M") or item.startswith("--memory")
                   for item in command[index + 1:]):
                return command
            return command[:index + 1] + ["-M", str(max_mb)] + command[index + 1:]
    return command


def _describe(decision: Admission) -> str:
    return (f"needs {decision.need_gb:g} GB, {decision.committed_gb:.1f} GB in use, "
            f"{decision.reserved_gb:.1f} GB reserved, limit {decision.limit_gb:g} GB "
            f"({decision.reason})")


def _say(message: str) -> None:
    print(f"governed-run: {message}", file=sys.stderr, flush=True)


def run_command(command: list[str], need_gb: float, cfg: GovernorConfig,
                lean_max_mb: Optional[int] = None, wait_sec: Optional[float] = None,
                on_timeout: str = REFUSE) -> int:
    """Run a child in its own session and clean up its lease and process group.

    Returns ``EXIT_REFUSED`` without starting anything when the job does not
    fit within ``wait_sec`` and ``on_timeout`` is ``"refuse"``.
    """
    if lean_max_mb:
        command = inject_lean_mem_cap(command, lean_max_mb)
    cfg.ensure_state_dir()
    lease = cfg.path(f"lease-{os.getpid()}.json")
    decision = admit(need_gb, cfg, wait_sec=wait_sec, on_timeout=on_timeout, lease=lease,
                     on_wait=lambda seen: _say("waiting: " + _describe(seen)))
    if not decision:
        _say("not started: " + _describe(decision))
        return EXIT_REFUSED
    if decision.forced:
        _say("starting anyway (--on-timeout run): " + _describe(decision))
    proc: Optional[subprocess.Popen[bytes]] = None
    forwarded = {"signal": None}

    def forward(signum: int, _frame: object) -> None:
        forwarded["signal"] = signum
        if proc is not None and proc.poll() is None:
            try:
                os.killpg(os.getpgid(proc.pid), signum)
                os.killpg(os.getpgid(proc.pid), signal.SIGCONT)
            except OSError:
                pass

    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP, signal.SIGQUIT):
        signal.signal(sig, forward)
    try:
        proc = subprocess.Popen(command, start_new_session=True)
        # A new session leads its own group; asking would fail if it already ended.
        record = {"pid": proc.pid, "pgid": proc.pid, "need_gb": need_gb,
                  "start_time": start_time_for_record(proc.pid), "started_at": time.time(),
                  "role": "running", "cmd": command}
        atomic_write_json(lease, record)
        return proc.wait()
    except FileNotFoundError:
        return 127
    except PermissionError:
        return 126
    finally:
        if proc is not None and proc.poll() is None:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGCONT)
                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                proc.wait(timeout=5.0)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                except OSError:
                    pass
        for leftover in (lease, lease.with_suffix(lease.suffix + ".lock")):
            try:
                leftover.unlink()
            except OSError:
                pass


def main(argv: Optional[list[str]] = None) -> int:
    """CLI entry point for governed-run."""
    parser = argparse.ArgumentParser(
        prog="governed-run", description="Start a command once the memory it needs is free. "
        f"Exits {EXIT_REFUSED} without starting it when there is no room.")
    parser.add_argument("--need-gb", type=need_gb_argument, default=4.0,
                        help="memory the command needs, in GB (default 4)")
    parser.add_argument("--wait-sec", type=seconds_argument, default=None,
                        help="how long to wait for room (default 1800)")
    parser.add_argument("--on-timeout", choices=ON_TIMEOUT, default=REFUSE,
                        help="refuse (default) or run the command when the wait ends")
    add_common_options(parser)
    parser.add_argument("--lean-max-mb", type=int, default=None)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    if args.command and args.command[0] == "--":
        args.command = args.command[1:]
    if not args.command:
        parser.error("a command is required after --")
    try:
        cfg = GovernorConfig.load(config_path=args.config, state_dir=args.state_dir)
    except ConfigError as exc:
        _say(str(exc))
        return EXIT_USAGE
    try:
        rc = run_command(args.command, args.need_gb, cfg, args.lean_max_mb,
                         wait_sec=args.wait_sec, on_timeout=args.on_timeout)
    except KeyboardInterrupt:  # only while waiting; a running command gets the signal itself
        _say("interrupted, not started")
        return EXIT_INTERRUPTED
    return 128 + (-rc) if rc < 0 else rc


if __name__ == "__main__":
    raise SystemExit(main())
