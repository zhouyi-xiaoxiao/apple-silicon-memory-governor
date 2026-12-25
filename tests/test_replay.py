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
        for name in ("m5max-128gb-swap-climb.jsonl", "m5max-128gb-swapin-burst.jsonl",
                     "m5max-128gb-fast-swap-climb.jsonl"):
            samples = recorded(name)
            self.assertGreater(len(samples), 10)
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


def closed_loop(cfg, gb_per_sec, phase=0.0, pause_helps=True, critical_after=15.0, interval=1.5, seconds=120.0,
                **fixed):
    """Swap that grows until the guard pauses the process behind it.

    ``phase`` (0 to 1) shifts the sampling against the climb. The kernel stays
    at CRITICAL for ``critical_after`` seconds after the pause that helped.
    Returns ``(seconds, action)`` pairs, counted from the first sample above
    the pause line, up to the first kill.
    """
    controller, paused, actions = GuardController(), 0, []
    step_gb = gb_per_sec * interval
    swap, crossed_at, helped_at = cfg.pause_swap_gb - step_gb * (1.0 + phase), None, None
    for index in range(int(seconds / interval)):
        now = 1000.0 + index * interval
        if crossed_at is None and swap >= cfg.pause_swap_gb:
            crossed_at = now
        level = 1 if crossed_at is None else 4
        if helped_at is not None and now - helped_at > critical_after:
            level = 2
        metrics = {"telemetry_valid": True, "compressor_segment_pct": 30.0, "swap_used_gb": swap,
                   "wired_projected_gb": 0.0, "disk_free_gb": 500.0, "vm_pressure_level": level, **fixed}
        step = controller.step(metrics, cfg, now=now, paused_count=paused)
        if step["kill"]:
            actions.append((now - crossed_at, "kill"))
            break
        if step["pause"]:
            controller.note_pause(now)
            paused += 1
            actions.append((now - crossed_at, "pause"))
            if pause_helps:
                helped_at = helped_at or now
        if helped_at is None:
            swap += step_gb
    return actions


class FastClimbTests(unittest.TestCase):
    """The pause and kill lines of a small Mac are less than 2 GB apart.

    Swap on the recorded 128 GB Mac grew by up to 19 GB in 11 s, so both lines
    can be crossed before a pause has had any effect, or within one sample.
    """

    RATES = (0.3, 0.5, 1.0, 1.6)  # GB per second
    PHASES = tuple(i / 10 for i in range(10))

    def test_the_fastest_rate_was_recorded_on_a_real_mac(self):
        rows = recorded("m5max-128gb-fast-swap-climb.jsonl")
        fastest = max((b["swap_used_gb"] - a["swap_used_gb"]) / (b["t"] - a["t"])
                      for a in rows for b in rows if 10 <= b["t"] - a["t"] <= 12)
        self.assertGreater(fastest, max(self.RATES))
        self.assertLess(fastest, 1.8)

    def test_a_pause_that_helps_is_not_followed_by_a_kill(self):
        for ram in SIZES:
            for rate in self.RATES:
                for phase in self.PHASES:
                    with self.subTest(ram=ram, rate=rate, phase=phase):
                        kinds = [kind for _, kind in closed_loop(config(ram), rate, phase)]
                        self.assertEqual(kinds, ["pause"])

    def test_a_pause_that_does_not_help_is_followed_by_a_kill_20_seconds_later(self):
        for ram in SIZES[:-1]:
            for rate in self.RATES:
                with self.subTest(ram=ram, rate=rate):
                    actions = closed_loop(config(ram), rate, pause_helps=False)
                    first_pause = actions[0][0]
                    self.assertEqual((actions[0][1], actions[-1][1]), ("pause", "kill"))
                    self.assertGreaterEqual(actions[-1][0] - first_pause, 20.0)
                    if rate >= 0.5:  # else the kill line itself is reached later than that
                        self.assertLess(actions[-1][0] - first_pause, 24.0)

    def test_the_kill_does_come_if_the_kernel_stays_at_critical(self):
        actions = closed_loop(config(8), 1.0, critical_after=1e9)
        self.assertEqual([kind for _, kind in actions], ["pause", "kill"])
        self.assertGreaterEqual(actions[1][0] - actions[0][0], 20.0)

    def test_the_compressor_lines_do_not_wait(self):
        cfg = config(8)
        over_the_kill_line = {"telemetry_valid": True, "swap_used_gb": 9.0, "vm_pressure_level": 4,
                              "disk_free_gb": 500.0}
        for seg, samples_needed in ((95.0, 1), (91.0, 3)):
            controller, kills = GuardController(), []
            for index, pct in enumerate([30.0] * 5 + [seg] * samples_needed):
                step = controller.step(dict(over_the_kill_line, compressor_segment_pct=pct), cfg,
                                       now=1000.0 + 1.5 * index, paused_count=1)
                kills.append(step["kill"])
            self.assertEqual(kills, [False] * (len(kills) - 1) + [True])

    def test_there_is_no_wait_once_the_disk_is_nearly_full(self):
        cfg = config(8)
        actions = closed_loop(cfg, 1.0, disk_free_gb=cfg.min_disk_free_gb - 0.1)
        self.assertEqual(actions[-1][1], "kill")
        self.assertLess(actions[-1][0], 6.0)

    def test_the_wait_is_configurable(self):
        for delay in (0.0, 60.0):
            actions = closed_loop(config(8, swap_kill_delay_sec=delay), 1.0, pause_helps=False)
            self.assertEqual(actions[-1][1], "kill")
            self.assertGreaterEqual(actions[-1][0], delay)
            self.assertLess(actions[-1][0], delay + 6.0)


class KillDelayTests(unittest.TestCase):
    """When the wait before a kill on the swap line starts, and when it starts over."""

    RED = {"telemetry_valid": True, "compressor_segment_pct": 30.0, "swap_used_gb": 14.0,
           "disk_free_gb": 500.0, "vm_pressure_level": 4}
    CALM = dict(RED, swap_used_gb=6.0, vm_pressure_level=1)

    def setUp(self):
        self.cfg, self.guard = config(16), GuardController()

    def first_kill(self, start, samples, paused_count=1):
        for index, metrics in enumerate(samples):
            if self.guard.step(metrics, self.cfg, now=start + index, paused_count=paused_count)["kill"]:
                return start + index
        return None

    def test_it_runs_even_when_nothing_can_be_paused(self):
        self.assertEqual(self.first_kill(100, [self.RED] * 60, paused_count=0), 122)

    def test_it_counts_from_when_the_pause_took_effect(self):
        """Writing the pause record can take 15 s on a slow disk."""
        self.assertIsNone(self.first_kill(100, [self.RED] * 3, paused_count=0))
        self.guard.note_pause(117)
        self.assertEqual(self.first_kill(118, [self.RED] * 60), 137)

    def test_further_pauses_and_a_dry_run_do_not_put_it_off_for_ever(self):
        for index in range(60):  # a dry run pauses nobody, so it says "pause" every time
            step = self.guard.step(self.RED, self.cfg, now=100 + index, paused_count=0)
            if step["kill"]:
                break
            if step["pause"]:
                self.guard.note_pause(100 + index)
        self.assertEqual(index, 22)

    def test_a_telemetry_blackout_does_not_start_it_over(self):
        self.assertIsNone(self.first_kill(100, [self.RED] * 15))
        self.assertIsNone(self.first_kill(115, [{"telemetry_valid": False}] * 5))
        self.assertEqual(self.first_kill(120, [self.RED] * 60), 122)

    def test_a_moment_of_relief_does_not_start_it_over(self):
        """Or a kernel level that flickers would put the kill off for ever."""
        for relief in (dict(self.RED, vm_pressure_level=1), dict(self.RED, swap_used_gb=11.9)):
            self.setUp()
            samples = ([self.RED] * 6 + [relief] * 2) * 20
            self.assertEqual(self.first_kill(100, samples), 122 + 4)  # the third red sample in a row after 122

    def test_it_starts_over_after_relief_and_after_a_resume(self):
        self.assertEqual(self.first_kill(100, [self.RED] * 60), 122)
        self.guard.note_kill(122)
        self.assertIsNone(self.first_kill(123, [self.CALM] * 30))
        self.assertEqual(self.first_kill(200, [self.RED] * 60), 222)
        self.setUp()
        self.assertIsNone(self.first_kill(100, [self.RED] * 20))
        self.guard.note_resume(120)  # its time limit ran out
        self.assertEqual(self.first_kill(120, [self.RED] * 60), 140)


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
