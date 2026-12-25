"""Pressure zones and debounced guard controller."""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

from .config import GovernorConfig

NORMAL, WARN, CRITICAL = 1, 2, 4
_LEVEL_BY_NAME = {"NORMAL": NORMAL, "WARN": WARN, "CRITICAL": CRITICAL}


def kernel_pressure_level(metrics: dict[str, Any]) -> int:
    """Return 1, 2 or 4 as the kernel reports it, or 0 when unknown."""
    level = metrics.get("vm_pressure_level")
    if level in (NORMAL, WARN, CRITICAL):
        return int(level)
    return _LEVEL_BY_NAME.get(str(metrics.get("vm_pressure", "")), 0)


def evaluate_zone(metrics: dict[str, Any], cfg: GovernorConfig) -> str:
    """Classify one sample while keeping wired memory advisory-only.

    A sample marked as unreadable is ``BLACKOUT``: its zeros mean nothing.

    With ``swap_needs_pressure`` (the default below the reference size) the
    pause line needs kernel level WARN and the kill line CRITICAL. Swap that
    is merely full of cold pages is then YELLOW, not a reason to stop anything.
    """
    if not metrics.get("telemetry_valid", True):
        return "BLACKOUT"
    seg = float(metrics.get("compressor_segment_pct", 0.0))
    swap = float(metrics.get("swap_used_gb", 0.0))
    level = kernel_pressure_level(metrics)
    may_pause = not cfg.swap_needs_pressure or level >= WARN
    may_kill = not cfg.swap_needs_pressure or level >= CRITICAL
    if seg >= cfg.kill_seg_pct or (swap >= cfg.kill_swap_gb and may_kill):
        return "RED_KILL"
    if seg >= cfg.pause_seg_pct or (swap >= cfg.pause_swap_gb and may_pause):
        return "ORANGE_PAUSE"
    if (swap >= cfg.pause_swap_gb or
            metrics.get("wired_projected_gb", 0.0) >= cfg.wired_warn_gb or
            metrics.get("disk_free_gb", cfg.min_disk_free_gb) < cfg.min_disk_free_gb):
        return "YELLOW"
    return "GREEN"


def is_storm_sample(metrics: dict[str, Any], cfg: GovernorConfig) -> bool:
    """True when pages are read back from swap fast *while* memory is short.

    A burst of swap-ins at NORMAL pressure is usually recovery: a big process
    has exited and others are reading their pages back.
    """
    rate = float(metrics.get("swapins_per_sec") or 0.0)
    return rate >= cfg.thrash_swapins_per_sec and kernel_pressure_level(metrics) >= WARN


@dataclass
class GuardController:
    """Three-sample debounce, cooldown, and hysteresis state machine.

    The first pause needs only three consecutive samples at or above the
    pause watermark: steady pressure is enough. *Additional* pauses, while a
    worker is already stopped, need the cooldown to elapse and pressure to
    have climbed since the previous pause, so one stabilising pause does not
    cascade through every worker.

    Where ``swap_kill_delay_sec`` is set, the swap kill line counts only that
    long after a pause was first due, or after the first pause took effect if
    that is later: on a small Mac a fast climb crosses both swap lines at once.
    The compressor lines never wait, and neither does a nearly full disk.

    A swap-in storm needs ``storm_samples`` consecutive samples. Where
    ``storm_pauses`` is set it counts as pause pressure; it never kills.
    """

    orange_streak: int = 0
    red_streak: int = 0
    seg_red_streak: int = 0
    storm_streak: int = 0
    resume_streak: int = 0
    last_pause_at: float = float("-inf")
    last_kill_at: float = float("-inf")
    last_resume_at: float = float("-inf")
    post_resume_grace_until: float = float("-inf")
    last_pause_seg: float = 0.0
    last_pause_swap: float = 0.0
    calm_streak: int = 0
    swap_kill_wait_from: float | None = None  # None: no pause is due
    paused_since_wait_began: bool = False
    last_seg: float = 0.0
    last_swap: float = 0.0
    resume_grace_sec: float = 5.0
    guard_degraded: bool = False
    errors: int = 0
    paused_count: int = 0
    records_outdated: bool = False  # the pause records on disk

    def step(self, metrics: dict[str, Any], cfg: GovernorConfig,
             now: float | None = None,
             paused_count: int | None = None) -> dict[str, Any]:
        """Advance state and return actions without sending signals."""
        current = time.monotonic() if now is None else now
        if paused_count is not None:
            self.paused_count = max(0, int(paused_count))
        if not metrics.get("telemetry_valid", False):
            self.orange_streak = self.red_streak = self.seg_red_streak = 0
            self.storm_streak = self.resume_streak = self.calm_streak = 0
            return {"zone": "BLACKOUT", "pause": False, "kill": False, "resume": False,
                    "evict_requested": False, "swap_storm": False}
        zone = evaluate_zone(metrics, cfg)
        seg = float(metrics.get("compressor_segment_pct", 0.0))
        swap = float(metrics.get("swap_used_gb", 0.0))
        self.last_seg, self.last_swap = seg, swap
        self.orange_streak = self.orange_streak + 1 if zone in {"ORANGE_PAUSE", "RED_KILL"} else 0
        self.red_streak = self.red_streak + 1 if zone == "RED_KILL" else 0
        self.seg_red_streak = self.seg_red_streak + 1 if seg >= cfg.kill_seg_pct else 0
        self.calm_streak = self.calm_streak + 1 if self.orange_streak == 0 else 0
        if self.calm_streak >= 3:
            self._restart_swap_kill_wait()
        elif self.orange_streak >= 3 and self.swap_kill_wait_from is None:
            self.swap_kill_wait_from = current
        storm_now = is_storm_sample(metrics, cfg)
        self.storm_streak = self.storm_streak + 1 if storm_now else 0
        storm = self.storm_streak >= cfg.storm_samples
        immediate_red = seg >= cfg.immediate_kill_seg_pct
        red = self.seg_red_streak >= 3 or (
            self.red_streak >= 3 and not self._swap_kill_must_wait(metrics, cfg, current))
        kill = ((immediate_red or red) and
                current - self.last_kill_at >= cfg.kill_cooldown_sec)
        if self.paused_count > 0:
            climbed = (seg >= self.last_pause_seg + cfg.pause_climb_seg_delta or
                       swap >= self.last_pause_swap + cfg.pause_climb_swap_delta)
            may_pause = climbed and current - self.last_pause_at >= cfg.pause_cooldown_sec
        else:
            may_pause = True
        storm_pause = storm and bool(cfg.storm_pauses)
        pause = ((self.orange_streak >= 3 or storm_pause) and not kill and may_pause and
                 current >= self.post_resume_grace_until)
        if storm_pause and zone in {"GREEN", "YELLOW"}:
            zone = "ORANGE_PAUSE"
        # Swapped-out pages stay on disk until something touches them, so on a
        # small Mac "the kernel is back to NORMAL" also counts as relief.
        swap_relieved = swap < cfg.resume_swap_gb or (
            bool(cfg.swap_needs_pressure) and kernel_pressure_level(metrics) == NORMAL)
        relieved = seg < cfg.resume_seg_pct and swap_relieved and not (
            storm_now and bool(cfg.storm_pauses))
        self.resume_streak = self.resume_streak + 1 if relieved else 0
        resume = (self.paused_count > 0 and self.resume_streak >= 3 and
                  current >= self.post_resume_grace_until and
                  current - self.last_pause_at >= cfg.resume_cooldown_sec and
                  current - self.last_resume_at >= cfg.resume_cooldown_sec)
        return {"zone": zone, "pause": pause, "kill": kill, "resume": resume,
                "evict_requested": (zone == "YELLOW" and
                                    metrics.get("wired_projected_gb", 0) >= cfg.evict_wired_gb),
                "swap_storm": storm}

    def _restart_swap_kill_wait(self) -> None:
        self.swap_kill_wait_from, self.paused_since_wait_began = None, False

    def _swap_kill_must_wait(self, metrics: dict[str, Any], cfg: GovernorConfig, now: float) -> bool:
        """True while a pause still has time to work and the disk has room."""
        if metrics.get("disk_free_gb", cfg.min_disk_free_gb) < cfg.min_disk_free_gb:
            return False
        started = now if self.swap_kill_wait_from is None else self.swap_kill_wait_from
        return now - started < float(cfg.swap_kill_delay_sec)

    def note_pause(self, now: float | None = None, seg: float | None = None,
                   swap: float | None = None) -> None:
        """Record a pause, its pressure level, and start the cascade cooldown."""
        self.last_pause_at = time.monotonic() if now is None else now
        self.last_pause_seg = self.last_seg if seg is None else float(seg)
        self.last_pause_swap = self.last_swap if swap is None else float(swap)
        # Only the first pause moves the start, or a kill could be put off for ever.
        if self.swap_kill_wait_from is not None and not self.paused_since_wait_began:
            self.swap_kill_wait_from, self.paused_since_wait_began = self.last_pause_at, True

    def note_kill(self, now: float | None = None) -> None:
        """Record a kill event."""
        self.last_kill_at = time.monotonic() if now is None else now

    def note_resume(self, now: float | None = None) -> None:
        """Record a resume and start the post-resume grace period."""
        current = time.monotonic() if now is None else now
        self.last_resume_at = current
        self.post_resume_grace_until = current + self.resume_grace_sec
        self._restart_swap_kill_wait()  # what goes on again must be given a pause first
