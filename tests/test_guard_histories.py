"""Random histories of a guard that acts, played against a made-up process table.

No real process is signalled. ``ps`` misses its time limit, the disk refuses a
write or takes it minutes later, the guard is killed in the middle of anything,
workers die, PIDs are reused, the clock jumps and the time zone changes. Whatever
happens, a process the guard stopped must be running again once a guard has
started again, and no signal that can hurt may reach a process the guard has to
leave alone.
"""
import copy
import os
import random
import signal
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from apple_silicon_memory_governor import signals
from apple_silicon_memory_governor.config import GovernorConfig
from apple_silicon_memory_governor.policy import GuardController

HISTORIES, STEPS = 150, 60
COOLDOWN = 20.0  # kill_cooldown_sec
ME = os.getuid()
SHELL, APP, TRAINER = "/bin/bash", "/Applications/Tool.app/Contents/MacOS/Tool", "/opt/bin/trainer"


class GuardKilled(BaseException):
    """The guard itself got SIGKILL: nothing in it runs after this."""


class World:
    """Processes, clocks and a disk, none of them reliable."""

    def __init__(self, seed):
        self.random = random.Random(seed)
        self.processes, self.disk, self.leases, self.broken_rules = {}, {}, [], []
        self.births, self.zone_hours = 0, 0
        self.last_pid = 10_000_000  # above every real PID, the one of this test included
        self.now, self.tick = 1_800_000_000.0, 0.0
        self.ps_silent = self.random.choice([0, 0.1, 0.5])
        self.disk_full = self.random.choice([0, 0.2])
        self.disk_stalls, self.stalled, self.late_write = self.random.choice([0, 0.3]), False, None
        self.guard_dies = self.random.choice([0, 0, 0.01])  # at each call it makes
        self.last_sigterm = float("-inf")  # from the guard that runs now
        for _ in range(4):
            self.start_job()

    def add(self, name=TRAINER, rss_gb=8.0, pgid=None, pid=None, uid=ME):
        self.births += 1
        if pid is None:
            self.last_pid += 1
            pid = self.last_pid
        self.processes[pid] = {"pid": pid, "pgid": pgid or pid, "uid": uid, "name": name, "rss_gb": rss_gb,
                               "born": self.births, "state": "S", "stopped_by_guard": False, "warned": False}
        return pid

    def start_job(self):
        kind = self.random.choice(["single", "family", "family", "script", "app", "someone else's"])
        if kind == "app":
            leader = self.add(APP, 20.0)
        elif kind == "someone else's":
            leader = self.add(uid=ME + 1, rss_gb=30.0)
        else:
            leader = self.add(SHELL, 0.01) if kind == "script" else self.add()
            for size in {"single": [], "family": [self.random.choice([0.1, 8.0]), 0.1], "script": [8.0]}[kind]:
                self.add(rss_gb=size, pgid=leader)
        if self.random.random() < 0.4:
            self.leases.append({"pid": leader, "need_gb": 4.0, "role": "running",
                                "start_time": self.started(self.processes[leader], utc=True)})

    def started(self, process, utc):
        shift = 0 if utc else self.zone_hours * 3600
        return time.strftime("%a %b %d %H:%M:%S %Y", time.gmtime(1_790_000_000 + process["born"] + shift))

    def happen(self):
        """Something the guard has no part in."""
        if self.processes and self.random.random() < 0.15:
            pid = self.random.choice(sorted(self.processes))
            del self.processes[pid]
            # The kernel does not hand out the number of a group that has members.
            if self.random.random() < 0.5 and all(p["pgid"] != pid for p in self.processes.values()):
                self.add(self.random.choice([TRAINER, APP]), pid=pid)
        if self.random.random() < 0.1:
            self.start_job()
        if self.random.random() < 0.05:
            self.zone_hours = self.random.randint(-11, 12)

    # What the guard calls.

    def maybe_kill_the_guard(self):
        if self.random.random() < self.guard_dies:
            raise GuardKilled

    def ps(self, command, env, **_kwargs):
        self.maybe_kill_the_guard()
        exiting = self.tick - self.last_sigterm < 6.0  # a large process gives back its memory: all is slow
        if self.random.random() < (0.5 if exiting and self.ps_silent else self.ps_silent):
            raise subprocess.TimeoutExpired(command, 2.0)
        utc = env.get("TZ") == "UTC0"
        if command[1] == "-axo":
            out = "".join(f"{p['pid']} 1 {p['pgid']} {p['uid']} {p['state']} {int(p['rss_gb'] * 1024 ** 2)} 01:00 "
                          f"{self.started(p, utc)} {p['name']}\n" for p in self.processes.values())
        else:
            p = self.processes.get(int(command[2]))
            out = "" if p is None else {"state=": p["state"], "comm=": p["name"], "args=": p["name"] + " --run",
                                        "lstart=": self.started(p, utc)}[command[4]] + "\n"
        return subprocess.CompletedProcess(command, 0, out.encode())

    def deliver(self, process, signum):
        if signum == signal.SIGCONT:
            process.update(state="S", stopped_by_guard=False)
            return
        if process["uid"] != ME or process["name"] != TRAINER:
            self.broken_rules.append(f"signal {signum} to a protected process")
        if signum == signal.SIGTERM:  # a group gets it all at once
            if 0 < self.tick - self.last_sigterm < COOLDOWN:
                self.broken_rules.append("terminated a second worker during the cooldown")
            self.last_sigterm = self.tick
        if signum == signal.SIGSTOP:
            if all(record["pgid"] != process["pgid"] for record in self.disk.values()):
                self.broken_rules.append("stopped without a record on disk")
            process.update(state="T", stopped_by_guard=True)
        elif signum == signal.SIGKILL or self.random.random() < 0.6:
            if signum == signal.SIGKILL and not process["warned"]:
                self.broken_rules.append("SIGKILL to a process that never got SIGTERM")
            del self.processes[process["pid"]]
        else:
            process["warned"] = True

    def kill(self, pid, signum):
        process = self.processes.get(pid)
        if process is None:
            raise ProcessLookupError
        if process["uid"] != ME:
            raise PermissionError
        if signum:
            self.maybe_kill_the_guard()
            self.deliver(process, signum)

    def killpg(self, pgid, signum):
        self.maybe_kill_the_guard()
        members = [p for p in self.processes.values() if p["pgid"] == pgid]
        if not members:
            raise ProcessLookupError
        for process in members:
            self.deliver(process, signum)

    def write_and_wait(self, _cfg, records):
        if self.stalled:
            self.broken_rules.append("waited for a stalled disk")
        return self.write_in_time(records)

    def write_in_time(self, records):
        """What GuardFiles.save_paused promises."""
        self.maybe_kill_the_guard()
        if self.stalled:
            if self.late_write is None:
                self.late_write = copy.deepcopy(records)
            return False
        self.late_write_arrives()
        if self.random.random() < self.disk_full:
            return False
        self.disk = copy.deepcopy(records)
        self.maybe_kill_the_guard()
        return True

    def late_write_arrives(self):
        if self.late_write is not None:
            self.disk, self.late_write = self.late_write, None

    def sleep(self, seconds):
        self.tick += max(seconds, 0.05)
        self.happen()


class RandomHistoryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.cfg = GovernorConfig(physical_memory_gb=16, state_dir=directory.name)

    def start_guard(self, world):
        """What run_guard does first. The new guard may be killed as well."""
        if world.random.random() < 0.5:
            world.late_write_arrives()
        world.late_write, world.last_sigterm = None, float("-inf")
        while True:
            paused = copy.deepcopy(world.disk)
            controller = GuardController(records_outdated=bool(paused))
            try:
                signals.resume_all_paused(self.cfg, paused, save=False)
                return controller, paused
            except GuardKilled:
                pass

    def live(self, world, seen):
        controller, paused = self.start_guard(world)
        compressor, swap, pressed_since, calm = 10.0, 0.0, None, 0
        for _ in range(STEPS):
            world.happen()
            world.tick += 1.5
            world.now += world.random.choice([1.5] * 20 + [400.0, -3600.0])
            if world.random.random() < 0.5:  # else it stays as it is
                compressor = world.random.choice([10.0] * 7 + [85.0] * 7 + [91.0] * 5 + [95.0])
            if world.random.random() < 0.1:
                swap = world.random.choice([0.0, 0.0, 12.5, 14.0])  # 14 is past the kill line
            sample = {"telemetry_valid": world.random.random() > 0.05, "vm_pressure_level": 4,
                      "compressor_segment_pct": compressor, "swap_used_gb": swap}
            if sample["telemetry_valid"]:
                pressed = compressor >= self.cfg.pause_seg_pct or swap >= self.cfg.pause_swap_gb
                calm = 0 if pressed else calm + 1
                if calm >= 3:  # relief is three samples in a row, like everything else
                    pressed_since = None
                elif pressed and pressed_since is None:
                    pressed_since = world.tick
            else:
                calm = 0
            decided_at = world.tick
            world.stalled = world.random.random() < world.disk_stalls
            if not world.stalled:
                world.late_write_arrives()
            seen["stalled"] += world.stalled
            try:
                step = signals.guard_step(self.cfg, sample, controller, paused, dry_run=False, now=world.now,
                                          save=world.write_in_time)
            except GuardKilled:
                seen["guard_killed"] += 1
                controller, paused = self.start_guard(world)
                pressed_since, calm = None, 0
                continue
            self.assertNotIn("error", step)
            for key in ("paused_pid", "killed_pid", "resumed"):
                seen[key] += bool(step.get(key))
            if step.get("killed_pid") and compressor < self.cfg.kill_seg_pct:
                seen["killed_for_swap"] += 1
                self.assertGreaterEqual(decided_at - pressed_since, self.cfg.swap_kill_delay_sec,
                                        "a pause had no time to work")
            if compressor < self.cfg.kill_seg_pct and swap < self.cfg.kill_swap_gb:
                late = [r for r in paused.values() if not 0 <= world.now - r["paused_at"] < self.cfg.max_pause_sec]
                self.assertEqual(late, [], "stopped for longer than max_pause_sec")
            if not (world.stalled or world.disk_full):
                self.assertEqual(set(world.disk), set(paused), "records on disk are out of date")
        world.stalled = False
        try:
            signals.resume_all_paused(self.cfg, paused)  # its exit handler
        except GuardKilled:
            pass
        self.start_guard(world)

    def test_nothing_stays_stopped_and_nothing_protected_is_hit(self):
        seen = {"paused_pid": 0, "killed_pid": 0, "resumed": 0, "guard_killed": 0, "stalled": 0,
                "killed_for_swap": 0}
        for seed in range(HISTORIES):
            world = World(seed)
            with self.subTest(seed=seed), patch.object(signals.subprocess, "run", world.ps), \
                    patch("os.kill", world.kill), patch("os.killpg", world.killpg), \
                    patch.object(signals, "save_paused_state", world.write_and_wait), \
                    patch.object(signals, "load_paused_state", lambda _cfg: copy.deepcopy(world.disk)), \
                    patch.object(signals, "read_active_leases", lambda _cfg: {"leases": world.leases}), \
                    patch.object(signals.time, "sleep", world.sleep), \
                    patch.object(signals.time, "monotonic", lambda: world.tick), \
                    patch.object(signals.time, "time", lambda: world.now):
                self.live(world, seen)
                self.assertEqual(world.broken_rules, [])
                self.assertEqual([p for p in world.processes.values() if p["stopped_by_guard"]], [])
        self.assertGreater(min(seen.values()), 20, seen)  # every kind of event did take place


if __name__ == "__main__":
    unittest.main()
