"""Replay memory samples through the policy: does it act at the right moment?

``tests/replay`` holds samples recorded on two Macs (128 GB and 16 GB, both in
normal use, neither in trouble). No recording of an exhausted small Mac exists,
so the per-size ramps below are constructed: the shape of the recorded 128 GB
swap climb, scaled until it crosses the lines of each size.
"""
import json
import tempfile
import unittest
from pathlib import Path

import frozen_0_1_1 as frozen
from apple_silicon_memory_governor.config import GovernorConfig
from apple_silicon_memory_governor.policy import GuardController

REPLAY = Path(__file__).resolve().parent / "replay"
SIZES = (8, 16, 24, 36, 64, 128)


def recorded(name):
    rows = [json.loads(line) for line in (REPLAY / name).read_text().splitlines()]
    return [{"telemetry_valid": True, "wired_projected_gb": 0.0, "disk_free_gb": 500.0, **row}
            for row in rows]


def config(ram, **kwargs):
    return GovernorConfig(physical_memory_gb=ram, state_dir=Path(tempfile.gettempdir()) / "asmg-unused",
                          **kwargs)


def replay(samples, cfg, interval=1.5):
    """Feed samples at the guard interval; assume every action takes effect."""
    controller, paused, actions = GuardController(), 0, []
    for index, metrics in enumerate(samples):
        now = 1000.0 + index * interval
        step = controller.step(metrics, cfg, now=now, paused_count=paused)
        if step["kill"]:
            controller.note_kill(now)
            paused = max(0, paused - 1)
            actions.append((index, "kill"))
        elif step["pause"]:
            controller.note_pause(now)
            paused += 1
            actions.append((index, "pause"))
        if step["resume"]:
            controller.note_resume(now)
            paused -= 1
            actions.append((index, "resume"))
    return actions, paused


def ramp(ram, peak_of_kill_line=1.15):
    """The recorded climb, scaled to this size, with kernel levels, then relief."""
    cfg = config(ram)
    rows = recorded("m5max-128gb-swap-climb.jsonl")
    factor = peak_of_kill_line * cfg.kill_swap_gb / max(row["swap_used_gb"] for row in rows)
    samples = []
    for row in rows:
        swap = row["swap_used_gb"] * factor
        level = 4 if swap >= cfg.kill_swap_gb else 2 if swap >= 0.8 * cfg.pause_swap_gb else 1
        # Eight guard ticks per recorded row, so that debouncing has time to work.
        samples += [dict(row, swap_used_gb=swap, vm_pressure_level=level)] * 8
    samples += [dict(rows[0], swap_used_gb=0.5 * cfg.resume_swap_gb, vm_pressure_level=1)] * 60
    return cfg, samples


class RecordedTests(unittest.TestCase):
    def test_a_normally_used_128_gb_mac_is_left_alone(self):
        for name in ("m5max-128gb-swap-climb.jsonl", "m5max-128gb-swapin-burst.jsonl"):
            samples = recorded(name)
            self.assertGreater(len(samples), 30)
            self.assertEqual(replay(samples, config(128)), ([], 0))

    def test_a_normally_used_16_gb_mac_is_left_alone(self):
        samples = recorded("m1pro-16gb-idle.jsonl") * 10
        self.assertGreater(samples[0]["swap_used_gb"], 5.0)
        self.assertEqual(replay(samples, config(16)), ([], 0))


class ConstructedRampTests(unittest.TestCase):
    def test_every_size_pauses_at_its_own_line_and_recovers(self):
        for ram in SIZES:
            with self.subTest(ram=ram):
                cfg, samples = ramp(ram)
                actions, paused = replay(samples, cfg)
                kinds = [kind for _, kind in actions]
                self.assertEqual(kinds[0], "pause")
                crossed = next(i for i, row in enumerate(samples) if row["swap_used_gb"] >= cfg.pause_swap_gb)
                self.assertEqual(actions[0][0], crossed + 2)  # the third sample above the line
                for index, kind in actions:
                    if kind == "kill":
                        self.assertGreaterEqual(samples[index]["swap_used_gb"], cfg.kill_swap_gb)
                self.assertIn("kill", kinds)
                self.assertEqual(paused, 0)  # nothing is left stopped when the ramp is over

    def test_kill_lines_out_of_reach_mean_pause_only(self):
        for ram in SIZES:
            cfg = config(ram, kill_swap_gb=9999.0, kill_seg_pct=999.0)
            samples = [dict(row, compressor_segment_pct=99.0) for row in ramp(ram)[1]]
            self.assertEqual({kind for _, kind in replay(samples, cfg)[0]}, {"pause"})
            self.assertEqual(cfg.pause_swap_gb, config(ram).pause_swap_gb)

    def test_0_1_1_slept_through_the_same_ramps(self):
        for ram in (8, 16, 24, 36):
            _, samples = ramp(ram)
            self.assertEqual({frozen.zone(row) for row in samples}, {"GREEN"})

    def test_the_same_ramp_at_normal_pressure_stops_nothing_on_a_small_mac(self):
        for ram in (8, 16, 24, 36, 64):
            cfg, samples = ramp(ram)
            self.assertEqual(replay([dict(row, vm_pressure_level=1) for row in samples], cfg), ([], 0))


class StormTests(unittest.TestCase):
    CALM = {"telemetry_valid": True, "compressor_segment_pct": 30.0, "swap_used_gb": 6.0,
            "wired_projected_gb": 0.0, "disk_free_gb": 500.0, "swapins_per_sec": 0.0,
            "vm_pressure_level": 2}
    STORM = dict(CALM, swapins_per_sec=6000.0)

    def test_sustained_swap_ins_under_pressure_pause_one_worker(self):
        actions, _ = replay([self.STORM] * 30, config(16))
        self.assertEqual(actions, [(4, "pause")])  # fifth sample; no cascade, never a kill

    def test_short_bursts_do_nothing(self):
        self.assertEqual(replay(([self.STORM] * 4 + [self.CALM]) * 10, config(16)), ([], 0))

    def test_swap_ins_at_normal_pressure_are_recovery_not_a_storm(self):
        for level in (1, 0, None):
            samples = [dict(self.STORM, vm_pressure_level=level)] * 40
            self.assertEqual(replay(samples, config(16)), ([], 0))

    def test_the_recorded_burst_counts_only_under_pressure(self):
        burst = recorded("m5max-128gb-swapin-burst.jsonl")
        self.assertEqual(replay([dict(row, vm_pressure_level=1) for row in burst], config(64)), ([], 0))
        actions, _ = replay([dict(row, vm_pressure_level=2) for row in burst], config(64))
        self.assertEqual(actions[0][1], "pause")

    def test_worker_is_resumed_when_the_storm_is_over(self):
        calm = dict(self.CALM, vm_pressure_level=1)
        actions, paused = replay([self.STORM] * 12 + [calm] * 12, config(16))
        self.assertEqual([kind for _, kind in actions], ["pause", "resume"])
        self.assertGreaterEqual(actions[1][0], 12)
        self.assertEqual(paused, 0)

    def test_on_128_gb_a_storm_is_reported_but_changes_nothing(self):
        controller, cfg = GuardController(), config(128)
        steps = [controller.step(self.STORM, cfg, now=100 + i, paused_count=0) for i in range(8)]
        self.assertTrue(steps[-1]["swap_storm"])
        self.assertEqual({step["zone"] for step in steps}, {"GREEN"})
        self.assertFalse(any(step["pause"] or step["kill"] for step in steps))

    def test_storm_threshold_and_length_are_configurable(self):
        eager = config(16, thrash_swapins_per_sec=100.0, storm_samples=2)
        actions, _ = replay([dict(self.STORM, swapins_per_sec=150.0)] * 3, eager)
        self.assertEqual(actions, [(1, "pause")])
        self.assertEqual(replay([self.STORM] * 30, config(16, storm_pauses=False)), ([], 0))


if __name__ == "__main__":
    unittest.main()
