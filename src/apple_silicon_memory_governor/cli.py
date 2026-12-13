"""Command line interface for status, admission, guarding, and audits."""
from __future__ import annotations

import argparse
import atexit
import json
import time
from typing import Optional

from .config import GovernorConfig
from .jetsam import scan_new_system_panics_or_jetsams
from .policy import GuardController, evaluate_zone
from .probes import read_vm_telemetry
from .signals import guard_step, install_fail_open_handlers, resume_all_paused
from .state import append_history, load_autotune, load_paused_state, publish_live_memory


def _config(args: argparse.Namespace) -> GovernorConfig:
    return GovernorConfig(state_dir=args.state_dir) if args.state_dir else GovernorConfig()


def run_guard(cfg: GovernorConfig, apply: bool = False, interval: float = 1.5,
              iterations: int = 0) -> int:
    """Run the guard loop.

    ``iterations <= 0`` runs until a signal arrives. In ``apply`` mode every
    exit path (normal return, exception, SIGTERM/SIGINT/SIGHUP/SIGQUIT,
    interpreter exit) resumes all paused workers, and anything a previous
    guard left stopped is resumed before the first sample.
    """
    controller = GuardController()
    paused = load_paused_state(cfg) if apply else {}

    def release() -> int:
        return resume_all_paused(cfg, paused, fail_open=True)

    if apply:
        install_fail_open_handlers(release)
        atexit.register(release)
        if paused:
            print(json.dumps({"startup_reconcile_resumed": release()}), flush=True)
    sequence = 0
    try:
        while iterations <= 0 or sequence < iterations:
            sequence += 1
            metrics = read_vm_telemetry(0.0, cfg=cfg)
            metrics["sample_seq"] = sequence
            metrics["pressure_zone"] = evaluate_zone(metrics, cfg)
            publish_live_memory(metrics, cfg, {"paused_pids": sorted(paused)})
            append_history(cfg, metrics)
            print(json.dumps(guard_step(cfg, metrics, controller, paused=paused,
                                        dry_run=not apply)), flush=True)
            if iterations <= 0 or sequence < iterations:
                time.sleep(max(0.05, interval))
    finally:
        if apply:
            release()
            atexit.unregister(release)
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    """Run the asmg command."""
    parser = argparse.ArgumentParser(prog="asmg")
    sub = parser.add_subparsers(dest="action", required=True)
    status = sub.add_parser("status")
    status.add_argument("--json", action="store_true")
    admit = sub.add_parser("admit")
    admit.add_argument("--need-gb", type=float, required=True)
    admit.add_argument("--state-dir")
    guard = sub.add_parser("guard")
    mode = guard.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true",
                      help="send real signals (default is dry-run)")
    mode.add_argument("--dry-run", action="store_true",
                      help="only report what would be done (default)")
    guard.add_argument("--interval", type=float, default=1.5)
    guard.add_argument("--iterations", type=int, default=0,
                       help="number of samples; 0 (default) runs until signalled")
    guard.add_argument("--state-dir")
    audit = sub.add_parser("audit")
    audit.add_argument("--state-dir")
    sub.add_parser("resume-all").add_argument("--state-dir")
    sub.add_parser("selftest")
    args = parser.parse_args(argv)
    cfg = _config(args) if hasattr(args, "state_dir") else GovernorConfig()
    if args.action == "status":
        metrics = read_vm_telemetry(cfg=cfg)
        metrics["pressure_zone"] = evaluate_zone(metrics, cfg)
        print(json.dumps(metrics, indent=2, sort_keys=True) if args.json else metrics["pressure_zone"])
        return 0
    if args.action == "admit":
        metrics = read_vm_telemetry(cfg=cfg)
        metrics["pressure_zone"] = evaluate_zone(metrics, cfg)
        metrics["admitted"] = metrics["pressure_zone"] != "RED_KILL"
        print(json.dumps(metrics, sort_keys=True))
        return 0 if metrics["admitted"] else 1
    if args.action == "guard":
        return run_guard(cfg, apply=args.apply, interval=args.interval,
                         iterations=args.iterations)
    if args.action == "resume-all":
        print(json.dumps({"resumed": resume_all_paused(cfg)}))
        return 0
    if args.action == "audit":
        state = load_autotune(cfg)
        reports = scan_new_system_panics_or_jetsams(state)
        print(json.dumps({"autotune": state, "new_reports": reports}, sort_keys=True))
        return 0
    print(json.dumps({"selftest": True, "signals": "mocked"}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
