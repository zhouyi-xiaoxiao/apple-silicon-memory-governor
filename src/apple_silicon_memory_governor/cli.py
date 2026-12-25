"""Command line interface for status, admission, guarding, and audits."""
from __future__ import annotations

import argparse
import atexit
import json
import os
import select
import sys
import time
from typing import Any, Optional

from .admission import ON_TIMEOUT, REFUSE, admit, check_need_gb
from .config import ConfigError, GovernorConfig
from .jetsam import scan_new_system_panics_or_jetsams
from .policy import GuardController, evaluate_zone
from .probes import read_vm_telemetry
from .selftest import run_selftest
from .signals import (acquire_guard_lock, guard_step, install_fail_open_handlers,
                      resume_all_paused)
from .state import GuardFiles, load_autotune, load_paused_state

EXIT_REFUSED = 1
EXIT_USAGE = 2
EXIT_ALREADY_RUNNING = 3
EXIT_INTERRUPTED = 130


def need_gb_argument(text: str) -> float:
    """argparse type for memory sizes."""
    try:
        return check_need_gb(float(text))
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected a number of GB >= 0, got {text!r}") from None


def seconds_argument(text: str) -> float:
    """argparse type for durations."""
    try:
        return check_need_gb(float(text))
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected seconds >= 0, got {text!r}") from None


def add_common_options(parser: argparse.ArgumentParser) -> None:
    """Options shared by both commands."""
    parser.add_argument("--state-dir", help="where state is kept (default: ASMG_STATE_DIR, "
                        "else ~/.local/state/apple-silicon-memory-governor)")
    parser.add_argument("--config", help="JSON config file (default: ASMG_CONFIG, "
                        "else ~/.config/apple-silicon-memory-governor/config.json)")


def _report(document: dict[str, Any]) -> None:
    """Print one line, or drop it while nobody reads the output.

    A guard that hangs in print() cannot resume what it has paused.
    """
    try:
        ready = select.select([], [sys.stdout], [], 0)[1]
    except (OSError, TypeError, ValueError):  # no file descriptor behind it
        ready = True
    if ready:
        print(json.dumps(document), flush=True)


def run_guard(cfg: GovernorConfig, apply: bool = False, interval: float = 1.5,
              iterations: int = 0) -> int:
    """Run the guard loop.

    ``iterations <= 0`` runs until a signal arrives. In ``apply`` mode every
    exit path (normal return, exception, SIGTERM/SIGINT/SIGHUP/SIGQUIT,
    interpreter exit) resumes all paused workers, and anything a previous
    guard left stopped is resumed before the first sample.
    """
    controller = GuardController()
    cfg.ensure_state_dir()
    files = GuardFiles(cfg)
    lock_fd: Optional[int] = None
    if apply:
        lock_fd = acquire_guard_lock(cfg)
        if lock_fd is None:
            print("asmg: another guard --apply is already using this state directory",
                  file=sys.stderr)
            return EXIT_ALREADY_RUNNING
    paused = load_paused_state(cfg) if apply else {}

    def release(save: bool = True) -> int:
        return resume_all_paused(cfg, paused, fail_open=True, save=save)

    if apply:
        install_fail_open_handlers(release)
        atexit.register(release)
        if paused:
            _report({"startup_reconcile_resumed": release(save=False)})
            controller.records_outdated = True  # the first step brings them up to date
    sequence = 0
    try:
        while iterations <= 0 or sequence < iterations:
            sequence += 1
            metrics = read_vm_telemetry(0.0, cfg=cfg)
            metrics["sample_seq"] = sequence
            metrics["pressure_zone"] = evaluate_zone(metrics, cfg)
            in_time = files.write_status(metrics, sorted(paused))
            step = guard_step(cfg, metrics, controller, paused=paused, dry_run=not apply,
                              save=files.save_paused)
            if not in_time:
                step["disk_stalled"] = True
            _report(step)
            if iterations <= 0 or sequence < iterations:
                time.sleep(max(0.05, interval))
    finally:
        if apply:
            release()
            atexit.unregister(release)
            if lock_fd is not None:
                os.close(lock_fd)
        files.close()
    return 0


def _status(cfg: GovernorConfig, as_json: bool) -> int:
    metrics = read_vm_telemetry(cfg=cfg)
    metrics["pressure_zone"] = evaluate_zone(metrics, cfg)
    if as_json:
        metrics["thresholds"] = cfg.thresholds()
        rounded = {key: round(value, 2) if isinstance(value, float) else value
                   for key, value in metrics.items()}
        print(json.dumps(rounded, indent=2, sort_keys=True))
    else:
        print(metrics["pressure_zone"])
    return 0


def _resume_all(cfg: GovernorConfig) -> int:
    # The record file belongs to the guard while one is running. Rewriting it
    # here could drop a record that the guard is adding at this moment.
    lock_fd = acquire_guard_lock(cfg)
    try:
        resumed = resume_all_paused(cfg, save=lock_fd is not None)
    finally:
        if lock_fd is not None:
            os.close(lock_fd)
    print(json.dumps({"resumed": resumed}))
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="asmg")
    sub = parser.add_subparsers(dest="action", required=True)
    status = sub.add_parser("status", help="print one sample and the lines in force")
    status.add_argument("--json", action="store_true")
    admission = sub.add_parser("admit", help="exit 0 if a job of this size fits, 1 if not")
    admission.add_argument("--need-gb", type=need_gb_argument, required=True)
    admission.add_argument("--wait-sec", type=seconds_argument, default=0.0,
                           help="how long to wait for room (default 0: answer now)")
    admission.add_argument("--on-timeout", choices=ON_TIMEOUT, default=REFUSE,
                           help="what to answer when the wait ends (default: refuse)")
    guard = sub.add_parser("guard", help="watch pressure and pause or stop workers")
    mode = guard.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true",
                      help="send real signals (default is dry-run)")
    mode.add_argument("--dry-run", action="store_true",
                      help="only report what would be done (default)")
    guard.add_argument("--interval", type=float, default=1.5)
    guard.add_argument("--iterations", type=int, default=0,
                       help="number of samples; 0 (default) runs until signalled")
    audit = sub.add_parser("audit", help="list memory-related system reports")
    resume = sub.add_parser("resume-all", help="resume every worker a guard left paused")
    selftest = sub.add_parser("selftest", help="check the probes, and pause and resume an own child")
    for command in (status, admission, guard, audit, resume, selftest):
        add_common_options(command)
    return parser


def _dispatch(args: argparse.Namespace, cfg: GovernorConfig) -> int:
    if args.action == "status":
        return _status(cfg, args.json)
    if args.action == "admit":
        decision = admit(args.need_gb, cfg, wait_sec=args.wait_sec, on_timeout=args.on_timeout)
        print(json.dumps(decision.as_dict(), sort_keys=True))
        return 0 if decision else EXIT_REFUSED
    if args.action == "guard":
        return run_guard(cfg, apply=args.apply, interval=args.interval,
                         iterations=args.iterations)
    if args.action == "resume-all":
        return _resume_all(cfg)
    if args.action == "audit":
        state = load_autotune(cfg)
        reports = scan_new_system_panics_or_jetsams(state)
        print(json.dumps({"autotune": state, "new_reports": reports}, sort_keys=True))
        return 0
    result = run_selftest(cfg)
    print(json.dumps(result, indent=2))
    return 0 if result["selftest"] else 1


def main(argv: Optional[list[str]] = None) -> int:
    """Run the asmg command."""
    args = _parser().parse_args(argv)
    try:
        cfg = GovernorConfig.load(config_path=args.config, state_dir=args.state_dir)
    except ConfigError as exc:
        print(f"asmg: {exc}", file=sys.stderr)
        return EXIT_USAGE
    try:
        return _dispatch(args, cfg)
    except KeyboardInterrupt:  # the normal way to end a dry run or a wait
        return EXIT_INTERRUPTED


if __name__ == "__main__":
    raise SystemExit(main())
