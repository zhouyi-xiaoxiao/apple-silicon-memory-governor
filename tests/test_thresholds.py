"""Defaults follow the machine; a 128 GB Mac keeps the 0.1.1 behaviour."""
import dataclasses
import json
import random
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import frozen_0_1_1 as frozen
from apple_silicon_memory_governor import config as config_module
from apple_silicon_memory_governor.config import ConfigError, GovernorConfig
from apple_silicon_memory_governor.policy import GuardController, evaluate_zone
from apple_silicon_memory_governor.state import load_autotune

NORMAL, WARN, CRITICAL = 1, 2, 4

#: RAM: (resume, pause, kill, pool, wired warning, smallest worker)
EXPECTED = {
    8: (5.42, 6.0, 6.77, 11.88, 5.88, 1.5),
    16: (10.84, 12.0, 13.55, 23.75, 11.75, 2.0),
    24: (16.26, 18.0, 20.32, 35.62, 17.62, 3.0),
    36: (24.39, 27.0, 30.48, 53.44, 26.44, 4.0),
    64: (43.35, 48.0, 54.19, 95.0, 47.0, 4.0),
    128: (56.0, 62.0, 70.0, 190.0, 94.0, 4.0),
}


def config(ram, **kwargs):
    return GovernorConfig(physical_memory_gb=ram, state_dir=Path(tempfile.gettempdir()) / "asmg-unused",
                          **kwargs)


def sample(seg=0.0, swap=0.0, level=None, wired=0.0, disk=500.0, rate=0.0, valid=True):
    metrics = {"telemetry_valid": valid, "compressor_segment_pct": seg, "swap_used_gb": swap,
               "wired_projected_gb": wired, "disk_free_gb": disk, "swapins_per_sec": rate}
    if level is not None:
        metrics["vm_pressure_level"] = level
    return metrics


class DerivedDefaultTests(unittest.TestCase):
    def test_table_for_common_sizes(self):
        for ram, (resume, pause, kill, pool, wired, worker) in EXPECTED.items():
            with self.subTest(ram=ram):
                cfg = config(ram)
                self.assertAlmostEqual(cfg.resume_swap_gb, resume, 1)
                self.assertAlmostEqual(cfg.pause_swap_gb, pause, 1)
                self.assertAlmostEqual(cfg.kill_swap_gb, kill, 1)
                self.assertAlmostEqual(cfg.effective_pool_gb, pool, 1)
                self.assertAlmostEqual(cfg.wired_warn_gb, wired, 1)
                self.assertEqual(cfg.min_worker_rss_gb, worker)
                self.assertEqual((cfg.resume_seg_pct, cfg.pause_seg_pct, cfg.kill_seg_pct),
                                 (74.0, 82.0, 90.0))

    def test_lines_are_reachable_and_ordered_at_every_size(self):
        previous = 0.0
        for ram in (4, 8, 16, 18, 24, 32, 36, 48, 64, 82, 83, 96, 128, 192, 256, 512):
            with self.subTest(ram=ram):
                cfg = config(ram)
                self.assertLess(cfg.kill_swap_gb, ram)
                self.assertLess(cfg.resume_swap_gb, cfg.pause_swap_gb)
                self.assertLess(cfg.pause_swap_gb, cfg.kill_swap_gb)
                self.assertGreaterEqual(cfg.pause_swap_gb, previous)
                self.assertLessEqual(cfg.min_worker_rss_gb, max(1.5, ram / 8))
                previous = cfg.pause_swap_gb

    def test_reference_rules_start_where_the_62_gb_line_does(self):
        for ram in (8, 16, 24, 36, 64):
            self.assertTrue(config(ram).swap_needs_pressure)
            self.assertTrue(config(ram).storm_pauses)
            self.assertEqual(config(ram).swap_kill_delay_sec, 20.0)
        for ram in (96, 128, 192):
            self.assertFalse(config(ram).swap_needs_pressure)
            self.assertFalse(config(ram).storm_pauses)
            self.assertEqual(config(ram).swap_kill_delay_sec, 0.0)

    def test_a_nearly_full_disk_lowers_the_lines(self):
        roomy = config(16, available_swap_gb=200.0)
        self.assertEqual(roomy.pause_swap_gb, 12.0)
        tight = config(16, available_swap_gb=10.0)
        self.assertAlmostEqual(tight.kill_swap_gb, 9.0, 1)
        self.assertLess(tight.effective_pool_gb, roomy.effective_pool_gb + 0.01)
        full = config(16, available_swap_gb=0.2)
        self.assertGreater(full.pause_swap_gb, 2.5)  # never down to "any swap at all"
        self.assertAlmostEqual(full.effective_pool_gb, 16.18, 1)

    def test_lowered_lines_on_a_big_mac_need_kernel_pressure(self):
        cfg = config(128, available_swap_gb=40.0)
        self.assertAlmostEqual(cfg.kill_swap_gb, 36.0, 1)
        self.assertTrue(cfg.swap_needs_pressure)
        self.assertNotIn(evaluate_zone(sample(swap=37.0, level=NORMAL), cfg), ("ORANGE_PAUSE", "RED_KILL"))

    def test_autotune_bounds_follow_the_pause_line(self):
        with tempfile.TemporaryDirectory() as directory:
            for ram, line in ((16, 12.0), (128, 62.0)):
                cfg = GovernorConfig(physical_memory_gb=ram, state_dir=Path(directory))
                self.assertEqual(load_autotune(cfg)["pause_swap_gb"], line)
            cfg.path("autotune.json").write_text('{"pause_swap_gb": 1000}')
            self.assertEqual(load_autotune(cfg)["pause_swap_gb"], 65.0)
            cfg.path("autotune.json").write_text('{"pause_swap_gb": 1}')
            self.assertEqual(load_autotune(cfg)["pause_swap_gb"], 54.0)


class MemorySizeTests(unittest.TestCase):
    """All lines hang on this number, so it is never guessed."""

    def test_a_slow_machine_is_not_mistaken_for_a_small_one(self):
        pages = {"SC_PHYS_PAGES": 8388608, "SC_PAGE_SIZE": 16384}
        with patch("subprocess.run", side_effect=subprocess.TimeoutExpired("sysctl", 1.0)), \
                patch("os.sysconf", side_effect=pages.__getitem__):
            self.assertEqual(GovernorConfig(state_dir="/tmp/asmg-unused").physical_memory_gb, 128.0)

    def test_an_unknown_size_is_an_error(self):
        for answer in ({"side_effect": OSError()}, {"side_effect": ValueError()}, {"return_value": -1}):
            with patch("os.sysconf", **answer), patch("subprocess.run", side_effect=OSError()), \
                    self.assertRaises(ConfigError):
                GovernorConfig(state_dir="/tmp/asmg-unused")

    def test_an_explicit_size_needs_no_probe(self):
        with patch("os.sysconf", side_effect=OSError()):
            cfg = GovernorConfig.load(environ={"ASMG_PHYSICAL_MEMORY_GB": "24", "ASMG_AVAILABLE_SWAP_GB": "90"})
        self.assertEqual(cfg.pause_swap_gb, 18.0)


class SmallMacZoneTests(unittest.TestCase):
    def test_16_gb_reaches_orange_and_red(self):
        cfg = config(16)
        self.assertEqual(evaluate_zone(sample(swap=12.5, level=WARN), cfg), "ORANGE_PAUSE")
        self.assertEqual(evaluate_zone(sample(swap=14.0, level=CRITICAL), cfg), "RED_KILL")

    def test_swap_alone_is_advice_while_the_kernel_is_content(self):
        cfg = config(16)
        for swap in (12.5, 14.0, 30.0):
            self.assertEqual(evaluate_zone(sample(swap=swap, level=NORMAL), cfg), "YELLOW")
            self.assertEqual(evaluate_zone(sample(swap=swap), cfg), "YELLOW")  # level unknown

    def test_warn_is_not_enough_to_kill(self):
        self.assertEqual(evaluate_zone(sample(swap=20.0, level=WARN), config(16)), "ORANGE_PAUSE")

    def test_compressor_lines_need_no_confirmation(self):
        self.assertEqual(evaluate_zone(sample(seg=82.0, level=NORMAL), config(16)), "ORANGE_PAUSE")
        self.assertEqual(evaluate_zone(sample(seg=90.0, level=NORMAL), config(16)), "RED_KILL")

    def test_level_can_come_from_its_name(self):
        metrics = dict(sample(swap=12.5), vm_pressure="WARN")
        self.assertEqual(evaluate_zone(metrics, config(16)), "ORANGE_PAUSE")

    def test_kernel_back_to_normal_resumes_although_swap_is_still_full(self):
        cfg, controller = config(16), GuardController()
        out = [controller.step(sample(swap=12.5, level=NORMAL), cfg, now=100 + i, paused_count=1)
               for i in range(3)]
        self.assertEqual([step["resume"] for step in out], [False, False, True])
        controller = GuardController()
        out = [controller.step(sample(swap=12.5, level=WARN), cfg, now=100 + i, paused_count=1)
               for i in range(3)]
        self.assertFalse(any(step["resume"] for step in out))


class ReferenceMachineTests(unittest.TestCase):
    """A 128 GB Mac must decide exactly as 0.1.1 did."""

    def test_zone_grid(self):
        cfg = config(128, available_swap_gb=1500.0)
        for seg in (0, 81.9, 82, 89.9, 90, 99):
            for swap in (0, 61.9, 62, 69.9, 70, 90):
                for wired in (0, 93.9, 94, 102, 120):
                    for disk in (10, 34.9, 35, 500):
                        for level in (None, NORMAL, WARN, CRITICAL):
                            metrics = sample(seg, swap, level, wired, disk)
                            self.assertEqual(evaluate_zone(metrics, cfg), frozen.zone(metrics), metrics)

    def test_random_walks_give_identical_decisions(self):
        self.compare_random_walks(128, ("zone", "pause", "kill", "resume", "evict_requested"), 25)

    def test_other_large_macs_pause_resume_and_kill_at_the_same_points(self):
        """Only the advisory lines for wired memory scale there."""
        for ram in (83, 96, 112, 127, 192, 512):
            with self.subTest(ram=ram):
                self.compare_random_walks(ram, ("pause", "kill", "resume"), 25)

    def compare_random_walks(self, ram, keys, seeds):
        cfg = config(ram)
        seen = dict.fromkeys(set(keys) - {"zone"}, 0)
        for seed in range(seeds):
            rng = random.Random(seed)
            old, new, now, paused = frozen.Controller(), GuardController(), 1000.0, 0
            seg, swap, wired = rng.uniform(60, 90), rng.uniform(40, 70), rng.uniform(60, 110)
            for _ in range(300):
                now += rng.choice((1.5, 1.5, 2.0, 6.0))
                seg = min(99.0, max(0.0, seg + rng.uniform(-4, 4)))
                swap = min(90.0, max(0.0, swap + rng.uniform(-4, 4)))
                wired = min(125.0, max(0.0, wired + rng.uniform(-6, 6)))
                metrics = sample(seg, swap, rng.choice((None, 1, 2, 4)), wired,
                                 rng.choice((20.0, 500.0, 500.0)), rng.choice((0.0, 9000.0)),
                                 valid=rng.random() > 0.02)
                expected = old.step(metrics, now, paused)
                actual = new.step(metrics, cfg, now=now, paused_count=paused)
                self.assertEqual({key: actual[key] for key in keys}, {key: expected[key] for key in keys})
                for key in seen:
                    seen[key] += bool(expected[key])
                if expected["kill"]:
                    old.note_kill(now)
                    new.note_kill(now)
                    paused = max(0, paused - 1)
                elif expected["pause"]:
                    old.note_pause(now, seg, swap)
                    new.note_pause(now, seg, swap)
                    paused += 1
                if expected["resume"]:
                    old.note_resume(now)
                    new.note_resume(now)
                    paused -= 1
        self.assertTrue(all(count > 20 for count in seen.values()), seen)


    def test_a_second_pause_needs_the_same_climb_as_before(self):
        for ram in (83, 96, 112, 128, 512):
            self.assertEqual(config(ram).pause_climb_swap_delta, 1.5)


class OverrideTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)

    def load(self, environ=None, file=None, **overrides):
        env = {"ASMG_STATE_DIR": str(self.dir / "state"), "ASMG_PHYSICAL_MEMORY_GB": "16",
               "ASMG_AVAILABLE_SWAP_GB": "500", **(environ or {})}
        if file is not None:
            path = self.dir / "config.json"
            path.write_text(file if isinstance(file, str) else json.dumps(file))
            env["ASMG_CONFIG"] = str(path)
        return GovernorConfig.load(environ=env, **overrides)

    def test_every_number_can_be_set_by_environment_and_by_file(self):
        names = config_module._NUMERIC_FIELDS
        self.assertGreater(len(names), 20)
        base = config(16, available_swap_gb=500.0)
        for name in names:
            wanted = getattr(base, name) + (1 if name in ("storm_samples",) else 0.05)
            with self.subTest(name=name):
                by_env = self.load({"ASMG_" + name.upper(): str(wanted)})
                self.assertAlmostEqual(getattr(by_env, name), wanted)
                # The variable for the RAM size set by load() above would win over the file.
                if name in ("physical_memory_gb", "available_swap_gb"):
                    continue
                self.assertAlmostEqual(getattr(self.load(file={name: wanted}), name), wanted)

    def test_no_number_is_left_out(self):
        skipped = {"state_dir", "protected_basenames", "protected_arg_substrings", "lock_marker_paths",
                   "swap_needs_pressure", "storm_pauses"}
        fields = {item.name for item in dataclasses.fields(GovernorConfig)}
        self.assertEqual(fields - skipped, set(config_module._NUMERIC_FIELDS))

    def test_switches(self):
        self.assertFalse(self.load({"ASMG_STORM_PAUSES": "off"}).storm_pauses)
        self.assertFalse(self.load(file={"swap_needs_pressure": False}).swap_needs_pressure)
        with self.assertRaises(ConfigError):
            self.load({"ASMG_STORM_PAUSES": "maybe"})

    def test_precedence_is_argument_environment_file_default(self):
        self.assertEqual(self.load().pause_swap_gb, 12.0)
        self.assertEqual(self.load(file={"pause_swap_gb": 11.0}).pause_swap_gb, 11.0)
        self.assertEqual(self.load({"ASMG_PAUSE_SWAP_GB": "11.5"}, {"pause_swap_gb": 11.0}).pause_swap_gb, 11.5)
        self.assertEqual(self.load({"ASMG_PAUSE_SWAP_GB": "11.5"}, pause_swap_gb=11.9).pause_swap_gb, 11.9)

    def test_status_lists_every_line_and_limit_that_decides_about_a_signal(self):
        listed = self.load({"ASMG_MAX_PAUSE_SEC": "60", "ASMG_SWAP_KILL_DELAY_SEC": "7"}).thresholds()
        self.assertEqual((listed["max_pause_sec"], listed["swap_kill_delay_sec"]), (60.0, 7.0))
        self.assertIn("pause_climb_swap_delta", listed)

    def test_other_lines_follow_an_overridden_one(self):
        low = self.load({"ASMG_PAUSE_SWAP_GB": "5"})
        self.assertLess(low.resume_swap_gb, 5.0)
        self.assertEqual(low.kill_swap_gb, 13.55)
        high = self.load({"ASMG_PAUSE_SWAP_GB": "20"})
        self.assertGreater(high.kill_swap_gb, 20.0)
        kill = self.load({"ASMG_KILL_SWAP_GB": "6"})
        self.assertTrue(kill.resume_swap_gb < kill.pause_swap_gb < 6.0)
        seg = self.load({"ASMG_KILL_SEG_PCT": "80"})
        self.assertTrue(seg.resume_seg_pct < seg.pause_seg_pct < 80.0)

    def test_contradictions_and_garbage_are_rejected(self):
        bad = [
            ({"ASMG_PAUSE_SWAP_GB": "9", "ASMG_KILL_SWAP_GB": "8"}, None),
            ({"ASMG_PAUSE_SWAP_GB": "abc"}, None),
            ({"ASMG_PAUSE_SWAP_GB": "nan"}, None),
            ({"ASMG_MAX_PAUSE_SEC": "inf"}, None),
            ({"ASMG_POOL_CAP_GB": "-1"}, None),
            ({"ASMG_STORM_SAMPLES": "0"}, None),
            ({"ASMG_STORM_SAMPLES": "2.5"}, None),
            ({}, "{not json"),
            ({}, "[1, 2]"),
            ({}, {"pause_swap": 9}),
            ({}, {"pause_swap_gb": True}),
            ({}, {"protected_basenames": "zsh"}),
            ({"ASMG_CONFIG": str(self.dir / "missing.json")}, None),
        ]
        for environ, file in bad:
            with self.subTest(environ=environ, file=file), self.assertRaises(ConfigError):
                self.load(environ, file)

    def test_file_can_add_protection_but_not_remove_it(self):
        cfg = self.load(file={"protected_basenames": ["my-trainer"], "protected_arg_substrings": ["keep-me"]})
        self.assertIn("my-trainer", cfg.protected_basenames)
        self.assertIn("ssh", cfg.protected_basenames)
        self.assertIn("keep-me", cfg.protected_arg_substrings)
        self.assertIn("/system/", cfg.protected_arg_substrings)


class ProtectionListTests(unittest.TestCase):
    def test_the_readme_names_everything_that_is_protected_from_the_start(self):
        """A user must be able to tell why the guard passes over a process."""
        readme = (Path(__file__).resolve().parent.parent / "README.md").read_text(encoding="utf-8").lower()
        safety = readme.split("## safety model")[1].split("\n## ")[0]
        cfg = config(16)
        for name in sorted(cfg.protected_basenames) + list(cfg.protected_arg_substrings):
            self.assertIn(f"`{name.lower()}`", safety)


if __name__ == "__main__":
    unittest.main()
