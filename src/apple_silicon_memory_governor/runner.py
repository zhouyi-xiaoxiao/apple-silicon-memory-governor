"""Admission wrapper for governed subprocesses."""
from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
from typing import Optional

from .config import GovernorConfig
from .probes import read_vm_telemetry
from .policy import evaluate_zone
from .state import atomic_write_json


def inject_lean_mem_cap(command: list[str], max_mb: int) -> list[str]:
    """Insert a Lean memory cap only when the command has none."""
    for index, token in enumerate(command):
        if os.path.basename(token) == "lean":
            if any(item == "-M" or item.startswith("-M") or item.startswith("--memory")
                   for item in command[index + 1:]):
                return command
            return command[:index + 1] + ["-M", str(max_mb)] + command[index + 1:]
    return command


def admit(need_gb: float, cfg: GovernorConfig) -> bool:
    """Wait for non-red admission with a bounded one-hour fail-open policy."""
    started = time.monotonic()
    while True:
        elapsed = time.monotonic() - started
        metrics = read_vm_telemetry(0.0, cfg=cfg)
        if evaluate_zone(metrics, cfg) != "RED_KILL":
            return True
        if elapsed >= 3600.0 or (elapsed >= 1800.0 and metrics.get("telemetry_valid")):
            return True
        time.sleep(min(5.0, max(0.1, 60.0 - elapsed % 60.0)))


def run_command(command: list[str], need_gb: float, cfg: GovernorConfig,
                lean_max_mb: Optional[int] = None) -> int:
    """Run a child in its own session and clean up its lease and process group."""
    if lean_max_mb:
        command = inject_lean_mem_cap(command, lean_max_mb)
    admit(need_gb, cfg)
    proc: Optional[subprocess.Popen[bytes]] = None
    lease = cfg.path(f"lease-{os.getpid()}.json")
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
        record = {"pid": proc.pid, "pgid": os.getpgid(proc.pid), "need_gb": need_gb,
                  "start_time": "", "started_at": time.time(), "cmd": command}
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
    parser = argparse.ArgumentParser(prog="governed-run")
    parser.add_argument("--need-gb", type=float, default=4.0)
    parser.add_argument("--state-dir", default=None)
    parser.add_argument("--lean-max-mb", type=int, default=None)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    if args.command and args.command[0] == "--":
        args.command = args.command[1:]
    if not args.command:
        parser.error("a command is required after --")
    cfg = GovernorConfig(state_dir=args.state_dir) if args.state_dir else GovernorConfig()
    rc = run_command(args.command, args.need_gb, cfg, args.lean_max_mb)
    return 128 + (-rc) if rc < 0 else rc


if __name__ == "__main__":
    raise SystemExit(main())
