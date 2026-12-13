"""Diagnostic report scanner for genuine system-wide memory pressure."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any


GLOBAL_MARKERS = ("vm-pageshortage", "vnode", "highwater", "memorystatus", "jetsam")


def _objects(path: Path) -> list[dict[str, Any]]:
    """Parse newline-delimited and two-line IPS JSON documents."""
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    found: list[dict[str, Any]] = []
    for line in lines:
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict):
            found.append(value)
    return found


def scan_diagnostics(root: Path = Path("/Library/Logs/DiagnosticReports")) -> list[dict[str, Any]]:
    """Return only memory-related global reports, filtering process limits."""
    reports = []
    try:
        paths = list(root.glob("*.ips")) + list(root.glob("*.panic"))
    except OSError:
        return reports
    for path in paths:
        text = path.name.lower() + " " + " ".join(json.dumps(item).lower() for item in _objects(path))
        if "per-process-limit" in text and not any(marker in text for marker in GLOBAL_MARKERS):
            continue
        if path.suffix == ".panic" or any(marker in text for marker in GLOBAL_MARKERS):
            reports.append({"path": str(path), "kind": path.suffix[1:], "global": True})
    return reports


def scan_new_system_panics_or_jetsams(state: dict[str, Any],
                                      root: Path = Path("/Library/Logs/DiagnosticReports")) -> list[dict[str, Any]]:
    """Return reports not previously observed by path and mtime."""
    seen = state.setdefault("seen_reports", {})
    fresh = []
    for report in scan_diagnostics(root):
        path = report["path"]
        try:
            marker = Path(path).stat().st_mtime_ns
        except OSError:
            continue
        if seen.get(path) != marker:
            seen[path] = marker
            fresh.append(report)
    return fresh
