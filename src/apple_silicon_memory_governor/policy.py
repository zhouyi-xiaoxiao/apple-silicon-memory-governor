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
    """Three-sample debounce, cooldown, and hysteresis state machine.

    The first pause needs only three consecutive samples at or above the
    pause watermark: steady pressure is enough. *Additional* pauses, while a
    worker is already stopped, need the cooldown to elapse and pressure to
    have climbed since the previous pause, so one stabilising pause does not
    cascade through every worker.
    """

    orange_streak: int = 0
    red_streak: int = 0
    resume_streak: int = 0
    last_pause_at: float = float("-inf")
    last_kill_at: float = float("-inf")
    last_resume_at: float = float("-inf")
    post_resume_grace_until: float = float("-inf")
    last_pause_seg: float = 0.0
    last_pause_swap: float = 0.0
    last_seg: float = 0.0
    last_swap: float = 0.0
    resume_grace_sec: float = 5.0
    guard_degraded: bool = False
    errors: int = 0
    paused_count: int = 0

    def step(self, metrics: dict[str, Any], cfg: GovernorConfig,
             now: float | None = None,
             paused_count: int | None = None) -> dict[str, Any]:
        """Advance state and return actions without sending signals."""
        current = time.monotonic() if now is None else now
        if paused_count is not None:
            self.paused_count = max(0, int(paused_count))
        if not metrics.get("telemetry_valid", False):
            self.orange_streak = self.red_streak = self.resume_streak = 0
            return {"zone": "BLACKOUT", "pause": False, "kill": False, "resume": False,
                    "evict_requested": False}
        zone = evaluate_zone(metrics, cfg)
        seg = float(metrics.get("compressor_segment_pct", 0.0))
        swap = float(metrics.get("swap_used_gb", 0.0))
        self.last_seg, self.last_swap = seg, swap
        self.orange_streak = self.orange_streak + 1 if zone in {"ORANGE_PAUSE", "RED_KILL"} else 0
        self.red_streak = self.red_streak + 1 if zone == "RED_KILL" else 0
        immediate_red = seg >= 94.0
        kill = ((immediate_red or self.red_streak >= 3) and
                current - self.last_kill_at >= cfg.kill_cooldown_sec)
        if self.paused_count > 0:
            climbed = (seg >= self.last_pause_seg + cfg.pause_climb_seg_delta or
                       swap >= self.last_pause_swap + cfg.pause_climb_swap_delta)
            may_pause = climbed and current - self.last_pause_at >= cfg.pause_cooldown_sec
        else:
            may_pause = True
        pause = (self.orange_streak >= 3 and not kill and may_pause and
                 current >= self.post_resume_grace_until)
        below = seg < cfg.resume_seg_pct and swap < cfg.resume_swap_gb
        self.resume_streak = self.resume_streak + 1 if below else 0
        resume = (self.paused_count > 0 and self.resume_streak >= 3 and
                  current >= self.post_resume_grace_until and
                  current - self.last_pause_at >= cfg.resume_cooldown_sec and
                  current - self.last_resume_at >= cfg.resume_cooldown_sec)
        return {"zone": zone, "pause": pause, "kill": kill, "resume": resume,
                "evict_requested": zone == "YELLOW" and metrics.get("wired_projected_gb", 0) >= 102.0}

    def note_pause(self, now: float | None = None, seg: float | None = None,
                   swap: float | None = None) -> None:
        """Record a pause, its pressure level, and start the cascade cooldown."""
        self.last_pause_at = time.monotonic() if now is None else now
        self.last_pause_seg = self.last_seg if seg is None else float(seg)
        self.last_pause_swap = self.last_swap if swap is None else float(swap)

    def note_kill(self, now: float | None = None) -> None:
        """Record a kill event."""
        self.last_kill_at = time.monotonic() if now is None else now

    def note_resume(self, now: float | None = None) -> None:
        """Record a resume and start the post-resume grace period."""
        current = time.monotonic() if now is None else now
        self.last_resume_at = current
        self.post_resume_grace_until = current + self.resume_grace_sec
