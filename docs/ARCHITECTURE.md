# Architecture & Safety Model

## 1. Why `Pages wired down` Alone Fails on Apple Silicon

On Apple Silicon unified memory, Metal buffers allocated by large models (such as `llama-server` or diffusion backends) are lazily unwired by macOS when idle and re-wired immediately on the next compute submission.

So `Pages wired down` alone is too small while a model is idle, and `wired + allocated` counts the same buffers twice while it is busy. The projection below takes the larger view and caps the sum. The README shows a reading.

Projected commitment formula:

```python
wired_projected_gb = max(
    wired_system_gb,
    gpu_alloc_gb,
    min(wired_system_gb + gpu_idle_gb, max(wired_system_gb, gpu_alloc_gb + min(wired_system_gb, 4.5))),
)
```

`vm_stat` prints compressed memory as `Pages occupied by compressor`; macOS 26.6 has no `Pages used by compressor` line.

What counts as committed, for admission:

```python
committed = max(wired + anonymous, wired_projected) + compressor + swap_used
```

An idle Metal buffer is pageable, so it is already part of `Anonymous pages`; while the GPU works on it, it is part of `Pages wired down`. File cache is left out because the kernel can drop it.

## 2. Four Core Safety Invariants

1. **Wired/Metal never triggers pause or kill**: `gpu_alloc_gb` and `wired_projected_gb` only drive `YELLOW` advisory telemetry and admission budgeting. Process intervention (`ORANGE_PAUSE` / `RED_KILL`) is driven exclusively by sustained XNU compressor-segment (`vm.compressor.segment`), swap, and `kern.memorystatus_vm_pressure_level` (`1=NORMAL, 2=WARN, 4=CRITICAL`) pressure over 3 consecutive samples, or by a swap-in storm over 5 (pause only). On Macs under about 83 GB the swap lines count only while the kernel reports pressure; see `THRESHOLDS.md`. The first pause does not require pressure to be rising; only cascading to a further worker does.
2. **Write-ahead durable pause & symmetric group resume**: Before sending `SIGSTOP`, the governor atomically writes `{pid, pgid, start_time, paused_at, group_stopped}` via a bounded `LOCK_NB` flock on a sidecar lock file + temporary file + `fsync` + `os.replace` + directory `fsync`. If persistence fails, no signal is sent; if the signal fails, the record is rolled back. On resume, `group_stopped` ensures symmetric `os.killpg(pgid, SIGCONT)` so child workers are never stranded in state `T`.
3. **Tri-state `LC_ALL=C` `lstart` identity verification & bounded pause**: `ps -o lstart=` prints five whitespace-separated tokens (`Sun Dec 13 01:27:04 2026`); the process snapshot is split into its fixed leading fields, those five tokens, and the remaining command name, which may itself contain spaces. `verified_lstart()` returns `True` (match after whitespace normalisation), `False` (dead or PID reused), or `None` (transient `ps` timeout). On `False` the record is dropped without signalling, except when the worker died while its whole group was stopped: the rest of the group is then resumed (the kernel does not reuse a group number while the group has members). The same check runs before `SIGTERM` and again before `SIGKILL`. On `None`, `guard_step` preserves the record for the next tick while fail-open shutdown handlers still send `SIGCONT`. `max_pause_sec` (default 180s) prevents indefinite freezes, including during telemetry blackouts.
4. **Fail-open recovery & `.ips` Jetsam filtering**: In `--apply` mode, `SIGTERM`, `SIGINT`, `SIGHUP`, `SIGQUIT`, `atexit`, loop exit, startup reconciliation, and 5 consecutive guard errors trigger `resume_all_paused()`. One `--apply` guard at a time may own a state directory (`guard.lock`), because two would overwrite each other's pause records. macOS two-line `.ips` Jetsam reports are parsed by `asmg audit`; reports never change a threshold.
