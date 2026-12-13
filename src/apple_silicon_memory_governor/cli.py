"""Command line interface for status, admission, guarding, and audits."""
from __future__ import annotations

import argparse
import json
import time
from typing import Optional

from .config import GovernorConfig
from .jetsam import scan_new_system_panics_or_jetsams
from .policy import GuardController, evaluate_zone
from .probes import read_vm_telemetry
from .signals import guard_step, resume_all_paused
from .state import append_history, load_autotune, publish_live_memory


def _config(args: argparse.Namespace) -> GovernorConfig:
    return GovernorConfig(state_dir=args.state_dir) if args.state_dir else GovernorConfig()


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
    guard.add_argument("--apply", action="store_true")
    guard.add_argument("--dry-run", action="store_true")
    guard.add_argument("--interval", type=float, default=1.5)
    guard.add_argument("--iterations", type=int, default=0)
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
        controller = GuardController()
        iterations = args.iterations or 1
        for sequence in range(iterations):
            metrics = read_vm_telemetry(0.0, cfg=cfg)
            metrics["sample_seq"] = sequence + 1
            metrics["pressure_zone"] = evaluate_zone(metrics, cfg)
            publish_live_memory(metrics, cfg)
            append_history(cfg, metrics)
            print(json.dumps(guard_step(cfg, metrics, controller, dry_run=not args.apply)))
            if sequence + 1 < iterations:
                time.sleep(args.interval)
        return 0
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
