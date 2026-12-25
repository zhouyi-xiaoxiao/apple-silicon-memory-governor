# Where the default thresholds come from

Up to 0.1.1 the swap lines were fixed at 62 GB (pause) and 70 GB (kill). They were chosen on a 128 GB Mac. A 16 GB Mac is unusable long before it has swapped 62 GB, so the guard never acted there. Since 0.2.0 the defaults are derived from physical memory and from the swap space the disk still allows.

GB in this project means GiB (1024³ bytes).

## Defaults by memory size

| Memory | Resume swap | Pause swap | Kill swap | Admission limit | Wired warning | Smallest worker | Swap lines need kernel pressure |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | :---: |
| 8 GB | 5.42 | 6.0 | 6.77 | 11.88 | 5.88 | 1.5 | yes |
| 16 GB | 10.84 | 12.0 | 13.55 | 23.75 | 11.75 | 2.0 | yes |
| 24 GB | 16.26 | 18.0 | 20.32 | 35.62 | 17.62 | 3.0 | yes |
| 36 GB | 24.39 | 27.0 | 30.48 | 53.44 | 26.44 | 4.0 | yes |
| 64 GB | 43.35 | 48.0 | 54.19 | 95.0 | 47.0 | 4.0 | yes |
| 128 GB | 56.0 | 62.0 | 70.0 | 190.0 | 94.0 | 4.0 | no |

`ASMG_PHYSICAL_MEMORY_GB=24 asmg status --json` prints the values for another size; the `thresholds` object of a plain `asmg status --json` shows the ones in force on your machine.

## Reasons

**Pause swap = 0.75 × memory, at most 62 GB.** Scaling the 128 GB line down in proportion (0.48 × memory) would put a 16 GB Mac at 7.75 GB. A 16 GB M1 Pro (macOS 27.2.1), read on 2026-12-24 during normal use, had 5.93 GB of swap in use while the kernel reported `NORMAL` pressure and no page was read back from swap in ten seconds. A line 1.8 GB above everyday use would stop innocent processes. 12 GB is twice that reading. Resume and kill keep their 0.1.1 ratio to the pause line (56 : 62 : 70).

**Below the 62 GB cap, swap lines need the kernel to agree.** Swap in use says how much was moved out at some point, not that memory is short now. So on Macs under about 83 GB, crossing the pause line pauses only at kernel level `WARN` or higher, and crossing the kill line kills only at `CRITICAL` (`kern.memorystatus_vm_pressure_level`). Otherwise the zone is `YELLOW` and nothing is signalled. For the same reason a paused worker is also resumed once the kernel is back to `NORMAL`, even if swap has not drained. Set `swap_needs_pressure` to `false` to get the plain 0.1.1 comparison.

**Below the cap, a kill for swap waits 20 s after the first pause** (`swap_kill_delay_sec`; 0 on larger Macs, as in 0.1.1). The kill line is 1.13 × the pause line. That leaves 8 GB between them at 128 GB of memory, but 1.55 GB at 16 GB and 0.77 GB at 8 GB. The guard takes a sample every 1.5 s and needs three. The fastest climb in the recordings of the 128 GB Mac was 19 GB of swap in 11 s, about 1.7 GB/s (`tests/replay/m5max-128gb-fast-swap-climb.jsonl`). At 0.5 GB/s swap on a 16 GB Mac is usually past both lines by the time the guard pauses, and at 1 GB/s an 8 GB Mac can cross both within one sample. Moving the lines apart instead would mean pausing at everyday swap use, or killing later on a Mac that climbs slowly. So the time is fixed, not the distance. The kernel level says how much memory is available now, so it can fall soon after the growth stops, while used swap stays high. 20 s is the same as `kill_cooldown_sec`, the time the guard already gives a kill to work; how long a small Mac really needs has not been measured. The time runs from the first pause, or from when a pause was due if nothing could be paused. Further pauses do not extend it. The paused worker shrinks in that time, so when a worker is chosen for termination it counts with the size it had when it was paused. The wait starts over when a worker is resumed, and once no pause line has been in force for three samples in a row: the compressor is below its own, and swap is below its own or the kernel at `NORMAL`. If the compressor has kept a pause going for longer than 20 s, a climb of swap past the kill line is therefore not given another 20 s.

There is no such wait for the compressor lines, which are the backstop during it, or while free disk space is below `min_disk_free_gb`. At the fastest recorded rate the smallest such line, 10 GB, lasts about 6 s, and a full disk hurts every program. So the wait needs room: with less than about 17 GB of swap in use plus free space on an 8 GB Mac, or 24 GB on a 16 GB one, free space is below that line before swap reaches the kill line, and nothing waits. The same holds whenever the disk is so full that the lines themselves are lowered (see Disk).

**Compressor lines stay at 74 / 82 / 90 % for every size.** They are a share of the kernel's own limit, and the kernel already sizes that limit per machine: `vm.compressor.segment.limit` was 838,860 on the 16 GB Mac and 2,516,582 on the 128 GB one.

**Admission limit = 1.48 × memory** (128 GB → 190 GB, as before). This one *is* scaled in proportion, because its failure mode is mild: a job that is refused can be retried, a process that is stopped wrongly cannot be un-interrupted.

**Swap-in storm = 3,500 pages/s for 5 samples at kernel level `WARN` or higher.** A page is 16 KB, so this is about 57 MB/s read back from swap. In three and a half days of recordings from the 128 GB Mac (94,886 samples, December 2026) 226 samples exceeded this rate, in 145 bursts. 132 of those lasted one or two samples, and no pause or kill line was reached in any of them. In some, memory in use had just dropped by tens of GB, which looks like processes reading their pages back after a large one left. That is why the rate alone does nothing.

**Second pause = 1.5 GB more swap than at the first**, as in 0.1.1; below the cap 1.5 GB × memory / 128, at least 0.25 GB, because the lines there are closer together too.

**Free disk = half the kill line, between 10 and 35 GB.** Below it the zone is `YELLOW` and a kill for swap does not wait. 35 GB is the 0.1.1 value, half of 70. The wired lines (94 and 102 GB at 128 GB) are scaled with memory and are only advice.

**Smallest worker = memory / 8, between 1.5 and 4 GB.** Pausing something smaller frees too little to matter and widens the set of processes that can be hit.

**Disk.** Swap files need free space. The guard counts on 90 % of swap in use plus free space on the swap volume. If that cannot hold the kill line, the lines drop to what it can hold, but never below a quarter of their default, and the rules for smaller Macs apply at any size: swap lines need kernel pressure, and a swap-in storm can pause a worker. The wait before a kill for swap is set as well, but has no effect unless space is freed later, because free space is below `min_disk_free_gb` by then. On a 128 GB Mac that happens when less than about 78 GB is available. This is read once, when the command starts.

**From 83 GB up the guard pauses, resumes and kills at the same points as 0.1.1.** `tests/test_thresholds.py` plays random walks through a frozen copy of the 0.1.1 rules for 83, 96, 112, 127, 128, 192 and 512 GB and requires identical decisions. On 128 GB the advisory zones are the same too; on other sizes the wired warning follows the memory, so `YELLOW` can start elsewhere. A storm is reported there (`swap_storm`) but does not pause anything.

## What has not been measured

Only the 16 GB and 128 GB Macs above were read, and neither was out of memory at the time. The 8, 24, 36 and 64 GB columns follow from the rules, not from measurements. The per-size ramps in `tests/test_replay.py` are constructed from the shape of a recorded climb, and the fast climbs there are simulated: swap grows at 0.3 to 1.6 GB/s until the guard pauses the process behind it, and the kernel stays at `CRITICAL` for 15 s after that. If you run `asmg guard` in its default dry-run mode on another size, `telemetry-history.jsonl` from the state directory is useful evidence in an issue.

## Changing a value

Every threshold and time limit listed below can be set in a JSON file (`~/.config/apple-silicon-memory-governor/config.json`, or `--config`, or `ASMG_CONFIG`) or with an environment variable: `ASMG_` plus the upper-case name. Order: environment, then file, then derived default.

| Name | Meaning |
| --- | --- |
| `physical_memory_gb`, `available_swap_gb` | what the defaults are derived from |
| `resume_swap_gb`, `pause_swap_gb`, `kill_swap_gb` | swap lines |
| `resume_seg_pct`, `pause_seg_pct`, `kill_seg_pct`, `immediate_kill_seg_pct` | compressor lines; the last one skips the three-sample wait |
| `swap_needs_pressure`, `storm_pauses` | `true` / `false` |
| `thrash_swapins_per_sec`, `storm_samples` | swap-in storm |
| `pool_cap_gb`, `admission_wait_sec`, `admission_poll_sec` | admission |
| `wired_warn_gb`, `evict_wired_gb` | advisory lines |
| `min_disk_free_gb` | free disk space below which the zone is `YELLOW` and a kill for swap does not wait |
| `min_worker_rss_gb` | smallest process considered |
| `max_pause_sec`, `pause_cooldown_sec`, `resume_cooldown_sec`, `kill_cooldown_sec`, `term_grace_sec` | timing |
| `swap_kill_delay_sec` | how long a pause gets to work before a kill for swap; 0 turns the wait off |
| `pause_climb_seg_delta`, `pause_climb_swap_delta` | how much worse it must get before a second worker is paused |

Two numbers are fixed: the guard waits for three samples in a row before it acts, unless the table says otherwise, and after a resume it pauses nobody for five seconds.

If you change the pause or kill line of a group, the others move only when they would otherwise be out of order. A resume line at or above its pause line is an error, and so are other contradictions, wrong types and unknown names in the file (exit code 2). `ASMG_*` variables with unknown names are ignored. The file may also contain `state_dir`, and `protected_basenames` / `protected_arg_substrings`, which add to the built-in lists.

To let the guard pause but never kill, put the kill lines out of reach: `{"kill_swap_gb": 9999, "kill_seg_pct": 999}`.
