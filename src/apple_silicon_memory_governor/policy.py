"""Pressure zones and debounced guard controller."""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

from .config import GovernorConfig


def evaluate_zone(metrics: dict[str, Any], cfg: GovernorConfig) -> str:
    """Classify pressure while keeping wired memory advisory-only."""
    seg = float(metrics.get("compressor_segment_pct", 0.0))
    swap = float(metrics.get("swap_used_gb", 0.0))
    if seg >= cfg.kill_seg_pct or swap >= cfg.kill_swap_gb:
        return "RED_KILL"
    if seg >= cfg.pause_seg_pct or swap >= cfg.pause_swap_gb:
        return "ORANGE_PAUSE"
    if (metrics.get("wired_projected_gb", 0.0) >= 94.0 or
            metrics.get("disk_free_gb", cfg.min_disk_free_gb) < cfg.min_disk_free_gb):
        return "YELLOW"
    return "GREEN"


@dataclass
class GuardController:
    """Three-sample debounce, cooldown, and hysteresis state machine."""

    orange_streak: int = 0
    red_streak: int = 0
    resume_streak: int = 0
    last_pause_at: float = 0.0
    last_kill_at: float = 0.0
    post_resume_grace_until: float = 0.0
    last_seg: float = 0.0
    last_swap: float = 0.0
    guard_degraded: bool = False
    errors: int = 0
    paused_count: int = 0

    def step(self, metrics: dict[str, Any], cfg: GovernorConfig,
             now: float | None = None) -> dict[str, Any]:
        """Advance state and return actions without sending signals."""
        current = time.monotonic() if now is None else now
        if not metrics.get("telemetry_valid", False):
            return {"zone": "BLACKOUT", "pause": False, "kill": False, "resume": False}
        zone = evaluate_zone(metrics, cfg)
        seg = float(metrics.get("compressor_segment_pct", 0.0))
        swap = float(metrics.get("swap_used_gb", 0.0))
        previous_seg, previous_swap = self.last_seg, self.last_swap
        self.last_seg, self.last_swap = seg, swap
        self.orange_streak = self.orange_streak + 1 if zone in {"ORANGE_PAUSE", "RED_KILL"} else 0
        self.red_streak = self.red_streak + 1 if zone == "RED_KILL" else 0
        climb = (seg >= previous_seg + cfg.pause_climb_seg_delta or
                 swap >= previous_swap + cfg.pause_climb_swap_delta)
        immediate_red = seg >= 94.0
        kill = ((immediate_red or self.red_streak >= 3) and
                current - self.last_kill_at >= cfg.kill_cooldown_sec)
        pause = (self.orange_streak >= 3 and not kill and
                 current - self.last_pause_at >= cfg.pause_cooldown_sec and climb)
        below = seg < cfg.resume_seg_pct and swap < cfg.resume_swap_gb
        self.resume_streak = self.resume_streak + 1 if below else 0
        resume = (self.paused_count > 0 and self.resume_streak >= 3 and current >= self.post_resume_grace_until and
                  current - self.last_pause_at >= cfg.resume_cooldown_sec)
        return {"zone": zone, "pause": pause, "kill": kill, "resume": resume,
                "evict_requested": zone == "YELLOW" and metrics.get("wired_projected_gb", 0) >= 102.0}

    def note_pause(self, now: float | None = None) -> None:
        """Record a pause and start anti-cascade cooldown."""
        self.last_pause_at = time.monotonic() if now is None else now
        self.paused_count += 1

    def note_kill(self, now: float | None = None) -> None:
        """Record a kill event."""
        self.last_kill_at = time.monotonic() if now is None else now

    def note_resume(self, now: float | None = None) -> None:
        """Record resume grace period."""
        current = time.monotonic() if now is None else now
        self.post_resume_grace_until = current + cfg_resume_grace()
        self.resume_streak = 0


def cfg_resume_grace() -> float:
    """Return the short post-resume stabilization interval."""
    return 5.0
