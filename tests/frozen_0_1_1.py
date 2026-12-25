"""The 0.1.1 decision rules, copied verbatim apart from the class layout.

Tests replay the same samples through this copy and the current code to prove
that a 128 GB Mac still gets the same decisions. Do not "fix" this file.
"""
from __future__ import annotations

PAUSE_SEG, PAUSE_SWAP = 82.0, 62.0
KILL_SEG, KILL_SWAP = 90.0, 70.0
RESUME_SEG, RESUME_SWAP = 74.0, 56.0
MIN_DISK_FREE = 35.0


def zone(metrics):
    seg = float(metrics.get("compressor_segment_pct", 0.0))
    swap = float(metrics.get("swap_used_gb", 0.0))
    if seg >= KILL_SEG or swap >= KILL_SWAP:
        return "RED_KILL"
    if seg >= PAUSE_SEG or swap >= PAUSE_SWAP:
        return "ORANGE_PAUSE"
    if (metrics.get("wired_projected_gb", 0.0) >= 94.0 or
            metrics.get("disk_free_gb", MIN_DISK_FREE) < MIN_DISK_FREE):
        return "YELLOW"
    return "GREEN"


class Controller:
    def __init__(self):
        self.orange_streak = self.red_streak = self.resume_streak = 0
        self.last_pause_at = self.last_kill_at = float("-inf")
        self.last_resume_at = self.post_resume_grace_until = float("-inf")
        self.last_pause_seg = self.last_pause_swap = 0.0

    def step(self, metrics, now, paused_count):
        if not metrics.get("telemetry_valid", False):
            self.orange_streak = self.red_streak = self.resume_streak = 0
            return {"zone": "BLACKOUT", "pause": False, "kill": False, "resume": False,
                    "evict_requested": False}
        current_zone = zone(metrics)
        seg = float(metrics.get("compressor_segment_pct", 0.0))
        swap = float(metrics.get("swap_used_gb", 0.0))
        self.orange_streak = self.orange_streak + 1 if current_zone in {"ORANGE_PAUSE", "RED_KILL"} else 0
        self.red_streak = self.red_streak + 1 if current_zone == "RED_KILL" else 0
        kill = (seg >= 94.0 or self.red_streak >= 3) and now - self.last_kill_at >= 20.0
        if paused_count > 0:
            climbed = seg >= self.last_pause_seg + 1.2 or swap >= self.last_pause_swap + 1.5
            may_pause = climbed and now - self.last_pause_at >= 10.0
        else:
            may_pause = True
        pause = (self.orange_streak >= 3 and not kill and may_pause and
                 now >= self.post_resume_grace_until)
        below = seg < RESUME_SEG and swap < RESUME_SWAP
        self.resume_streak = self.resume_streak + 1 if below else 0
        resume = (paused_count > 0 and self.resume_streak >= 3 and
                  now >= self.post_resume_grace_until and
                  now - self.last_pause_at >= 5.0 and now - self.last_resume_at >= 5.0)
        return {"zone": current_zone, "pause": pause, "kill": kill, "resume": resume,
                "evict_requested": (current_zone == "YELLOW" and
                                    metrics.get("wired_projected_gb", 0) >= 102.0)}

    def note_pause(self, now, seg, swap):
        self.last_pause_at, self.last_pause_seg, self.last_pause_swap = now, seg, swap

    def note_kill(self, now):
        self.last_kill_at = now

    def note_resume(self, now):
        self.last_resume_at, self.post_resume_grace_until = now, now + 5.0
