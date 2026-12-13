# Changelog

## 0.1.1

Fixes for `guard --apply`. Dry-run behaviour is unchanged apart from output keys.

- **Fixed: paused workers were never resumed.** The process snapshot split `ps` output on whitespace, but `lstart` is five tokens (`Sun Dec 13 01:27:04 2026`). The stored start time was only the weekday, so the identity check before `SIGCONT` always failed. The snapshot parser now keeps `lstart` whole and handles command names with spaces. Records written by 0.1.0 are still resumable.
- **Fixed: steady pressure never paused.** The first pause required pressure to be higher than the previous sample. Now three consecutive samples above the watermark are enough; the climb check applies only to pausing additional workers.
- **Fixed: `guard` ran a single sample by default**, so the three-sample debounce could never complete. `--iterations 0` (the default) now runs until signalled.
- **Fixed: no resume on exit.** `guard --apply` now resumes all paused workers on SIGTERM/SIGINT/SIGHUP/SIGQUIT, normal exit and errors, and reconciles leftovers at startup.
- **Fixed: pause state is now written before `SIGSTOP`** (as the README already claimed), under a kernel `flock` instead of an `O_EXCL` lock file that a crashed writer could leave behind.
- Added: `max_pause_sec` is enforced; resume releases one worker per tick; records for dead or reused PIDs are dropped instead of kept forever; the same worker is not paused twice; lease-holding workers are preferred; a corrupt state file is moved aside; zombie processes count as exited during termination; `governed-run` removes its lease lock file.
- Changed: `resume_one()` returns `"resumed"`, `"gone"` or `"retry"` instead of a bool. `guard` output uses `would_pause_pid` / `would_kill_pid` in dry-run and `paused_pid` / `killed_pid` only when a signal was sent.
