# Changelog

## 0.2.0

Makes the governor useful on Macs with less than 128 GB, and makes `--need-gb` mean something.

### Upgrading from 0.1.1

- **128 GB Macs:** the guard decides to pause, resume and kill at the same points as before. So do other Macs from 83 GB up. Tests replay samples through a frozen copy of the 0.1.1 rules to hold this. The exception is a disk with little room: when swap in use plus free space is below about 78 GB, the lines are lower and the rules for smaller Macs apply. Which process is picked has changed in the cases listed under Fixed.
- **Macs below about 83 GB:** the guard now acts. In 0.1.1 it waited for 62 GB of swap, which these machines do not reach. Run it without `--apply` first and look at what it would do.
- **`governed-run` can refuse.** It exits with 75 and does not start the command if there is no room within 30 minutes. 0.1.1 always started it in the end. `--on-timeout run` restores that.
- **`asmg admit`** answers no for jobs that do not fit, whenever a pause line is reached, and while the kernel reports `CRITICAL`; 0.1.1 answered no only in the kill zone. Its output is now the decision (`admitted`, `reason`, `projected_gb`, ...) instead of the whole telemetry sample; use `asmg status --json` for that.
- **`asmg selftest`** exits with 1 if a check fails.
- `effective_committed_gb` now counts wired, anonymous, compressed and swapped memory, plus idle GPU memory that no process is charged for. It used to be wired plus swap only. `swapins_per_sec` is now pages per second; it used to be the growth of used swap in bytes.
- Jobs started by a 0.1.1 `governed-run` that are still running are no longer preferred as workers, because their lease has no start time.
- Pause records hold UTC times now. 0.2.0 understands the records of older versions, but 0.1.1 does not understand the new ones. Before going back to 0.1.1, stop the guard and run `asmg resume-all`.
- In the Python API, `runner.admit()` returns an `Admission` object (true or false in a condition), `GovernorConfig` fields that depend on memory are filled in when left at `None`, and the unused fields `pause_swapfiles` and `resume_swapfiles` are gone.

### Added

- Default lines derived from physical memory and available swap space, with a table and reasons in `docs/THRESHOLDS.md`. Every threshold can be set in a JSON file or with an `ASMG_*` variable.
- On Macs below about 83 GB, swap lines act only while the kernel reports memory pressure.
- On Macs below about 83 GB, a kill for swap waits 20 s after the first pause (`swap_kill_delay_sec`). The two lines are so close there that a fast climb crosses both before a pause can work. The wait does not apply to the compressor lines or when free disk space is below `min_disk_free_gb`.
- The README lists every process name and path that is protected from the start.
- Swap-in storm detection: many pages per second read back from swap, for several samples, under kernel pressure. It can pause a worker on smaller Macs. On larger ones it is only reported, unless the disk has little room.
- `--wait-sec`, `--on-timeout`, `--config`, and `--state-dir` on every command. `asmg status --json` lists the thresholds in force.
- `asmg selftest` checks every probe and pauses and resumes a process it starts itself.
- `telemetry-history.jsonl` also records the kernel pressure level and the swap-in rate, which the lines for smaller Macs depend on.

### Fixed

- `--need-gb` was ignored.
- `selftest` printed `true` without testing anything.
- A reused PID could be terminated in place of the worker it once belonged to; the start time is now checked before `SIGTERM` and before `SIGKILL`. It is also checked again between writing the pause record and `SIGSTOP`, because the write can take seconds.
- A lease left behind by a killed `governed-run` could mark an unrelated process as a worker.
- If a paused worker was killed, from outside or by the guard, the other members of its process group could stay stopped for good.
- If the time zone changed while a worker was paused, or `asmg resume-all` ran with another `TZ`, the worker was taken for a stranger, its record was dropped and it stayed stopped.
- `max_pause_sec` did not end a pause while `ps` gave no answer, or after the clock had been set back.
- A pause record file that could not be read for a moment was treated as corrupt and moved aside, and the workers in it stayed stopped. This is now an error, and the file stays where it is.
- If the guard was told to exit in the instant after it had paused a worker, that worker stayed stopped and its record was lost.
- A guard whose output nobody read, as in `asmg guard --apply | less` or after Ctrl-S in the terminal, hung in the middle of its loop, and what it had paused stayed stopped. It now drops those lines and goes on.
- The guard wrote its status file before every decision and waited for the disk. On an overloaded M5 Max renaming one small file took up to 343 s, and until then the guard neither paused, resumed nor terminated anything. A thread now writes the status file and the history. While the disk is stalled, the guard drops samples and pauses nothing, but still resumes and terminates.
- Two guards with `--apply` could overwrite each other's pause records and leave a worker stopped. The second one now exits with code 3. `asmg resume-all` no longer rewrites the records of a running guard either.
- The GPU probe looked for the wrong registry entry and fell back to dumping the whole I/O registry on every sample, which took 1.6 to 2.5 s on an M5 Max against a 2 s limit. It now asks the accelerator directly (0.03 to 0.08 s).
- `sysctl` values were matched by position, so a name unknown to an older macOS shifted all the following ones.
- `governed-run` exited with 1 and a traceback when the command had already ended before its process group was looked up. It now returns the exit code of the command.
- `swapfile_count` was always 0 because the wrong directory was read.
- `asmg status` showed `GREEN` when the telemetry could not be read. It now shows `BLACKOUT`.
- Login shells, which `ps` shows as `-zsh` or `-bash`, were not recognised as shells. A command in `$(...)` runs in the process group of its shell, so the shell of a terminal window could be stopped or killed together with that command. `dash`, `ksh`, `csh`, `tcsh` and `fish` are now protected by name as well.
- A process whose arguments `ps` did not return in time counted as unprotected.
- When a kill zone lasted longer than `max_pause_sec`, the paused worker was meant to be terminated first. But it was passed over once its resident size had shrunk below the minimum, as happens when a stopped process is compressed or swapped out, and a running process was terminated instead. If the worker was gone and its PID had been reused, the new process took its place in line.
- A paused worker is ranked by the size it had when it was paused. Its resident size shrinks while it is stopped, so a smaller process that had nothing to do with it could be terminated in its place.
- When a governed job was a shell script, the large processes it started were not preferred over unrelated ones.
- Ctrl-C printed a traceback. `asmg` and a waiting `governed-run` now exit with 130.
- Swap figures could be misread in locales with a decimal comma.

### Known limits

- Only a 128 GB and a 16 GB Mac were read to set the defaults. See "What has not been measured" in `docs/THRESHOLDS.md`.

## 0.1.1

Fixes for `guard --apply`. Dry-run behaviour is unchanged apart from output keys.

- **Fixed: paused workers were never resumed.** The process snapshot split `ps` output on whitespace, but `lstart` is five tokens (`Sun Dec 13 01:27:04 2026`). The stored start time was only the weekday, so the identity check before `SIGCONT` always failed. The snapshot parser now keeps `lstart` whole and handles command names with spaces. Records written by 0.1.0 are still resumable.
- **Fixed: steady pressure never paused.** The first pause required pressure to be higher than the previous sample. Now three consecutive samples above the watermark are enough; the climb check applies only to pausing additional workers.
- **Fixed: `guard` ran a single sample by default**, so the three-sample debounce could never complete. `--iterations 0` (the default) now runs until signalled.
- **Fixed: no resume on exit.** `guard --apply` now resumes all paused workers on SIGTERM/SIGINT/SIGHUP/SIGQUIT, normal exit and errors, and reconciles leftovers at startup.
- **Fixed: pause state is now written before `SIGSTOP`** (as the README already claimed), under a kernel `flock` instead of an `O_EXCL` lock file that a crashed writer could leave behind.
- Added: `max_pause_sec` is enforced; resume releases one worker per tick; records for dead or reused PIDs are dropped instead of kept forever; the same worker is not paused twice; lease-holding workers are preferred; a corrupt state file is moved aside; zombie processes count as exited during termination; `governed-run` removes its lease lock file.
- Changed: `resume_one()` returns `"resumed"`, `"gone"` or `"retry"` instead of a bool. `guard` output uses `would_pause_pid` / `would_kill_pid` in dry-run and `paused_pid` / `killed_pid` only when a signal was sent.
