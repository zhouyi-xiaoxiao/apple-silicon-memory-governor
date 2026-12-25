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
idle_mapped = max(0, wired_projected - wired - charged_to_gpu_processes)
committed = wired + anonymous + compressor + swap_used + idle_mapped
```

File cache is left out because the kernel can drop it. Idle GPU memory needs more care, because the counter it shows up in depends on how the buffer was made. Two 4 GB buffers on an M5 Max (macOS 26.6, 2026-12-24), read while the GPU was using them and two seconds later:

| Buffer | In use | Idle | Charged to the process |
| --- | --- | --- | --- |
| allocated by Metal and filled by the GPU | wired +4.1 GB | anonymous +4.1 GB | 4.12 GB |
| a file mapped into memory and passed to Metal without a copy | wired +4.1 GB | file cache +4.0 GB | 0.37 GB |

The first kind is in the sum already, as anonymous memory or, once it is moved out, as compressed or swapped memory. The second kind is not: the kernel can drop its pages, but all of them have to come back when the model runs again. `idle_mapped` stands for it. It is what the projection expects on top of wired memory, minus everything charged to the processes that use the GPU (`proc_pid_rusage`, which needs no special rights for your own processes).

This is an estimate. It is too low when those processes also hold a lot of ordinary memory, and compressed pages count at their compressed size although they grow again when they are used.

## 2. Four Core Safety Invariants

1. **Wired/Metal never triggers pause or kill**: `gpu_alloc_gb` and `wired_projected_gb` only drive `YELLOW` advisory telemetry and admission budgeting. Process intervention (`ORANGE_PAUSE` / `RED_KILL`) is driven exclusively by sustained XNU compressor-segment (`vm.compressor.segment`), swap, and `kern.memorystatus_vm_pressure_level` (`1=NORMAL, 2=WARN, 4=CRITICAL`) pressure over 3 consecutive samples, or by a swap-in storm over 5 (pause only). On Macs under about 83 GB the swap lines count only while the kernel reports pressure, and a kill for swap waits 20 s after the first pause; see `THRESHOLDS.md`. The first pause does not require pressure to be rising; only cascading to a further worker does.
2. **Write-ahead durable pause & symmetric group resume**: Before sending `SIGSTOP`, the governor atomically writes `{pid, pgid, start_time, paused_at, group_stopped, rss_gb}` via a bounded `LOCK_NB` flock on a sidecar lock file + temporary file + `fsync` + `os.replace` + directory `fsync`. If persistence fails, no signal is sent; if the worker is no longer the same process once the record is written, or the signal fails, the record is rolled back. On resume, `group_stopped` ensures symmetric `os.killpg(pgid, SIGCONT)` so child workers are never stranded in state `T`.
3. **Tri-state `LC_ALL=C` `lstart` identity verification & bounded pause**: `ps -o lstart=` prints five whitespace-separated tokens (`Sun Dec 13 01:27:04 2026`), here always in UTC so that a change of time zone does not make a worker look like a stranger; the process snapshot is split into its fixed leading fields, those five tokens, and the remaining command name, which may itself contain spaces. `verified_lstart()` returns `True` (match after whitespace normalisation), `False` (dead or PID reused), or `None` (transient `ps` timeout). On `False` the record is dropped without signalling, except when the worker's whole group was stopped: the rest of the group is then resumed (the kernel does not reuse a group number while the group has members). The same check runs before `SIGTERM` and again before `SIGKILL`. On `None`, a resume after relief waits for the next tick, while shutdown handlers and an expired `max_pause_sec` (default 180s) send `SIGCONT` anyway. The time limit also holds during telemetry blackouts, after the clock was set back, and while nobody reads the output of the guard, which then drops lines instead of waiting. For the same reason a thread writes the status file and the history. If the disk has not taken the last sample after another second, the guard drops the new one and goes on resuming and terminating. It waits up to 15 s for a pause record; if that is not on disk by then, nothing is paused.
4. **Fail-open recovery & `.ips` Jetsam filtering**: In `--apply` mode, `SIGTERM`, `SIGINT`, `SIGHUP`, `SIGQUIT`, `atexit`, loop exit, startup reconciliation, and 5 consecutive guard errors trigger `resume_all_paused()`. One `--apply` guard at a time may own a state directory (`guard.lock`), because two would overwrite each other's pause records; `asmg resume-all` sends its signals but leaves the record file to a guard that is running. macOS two-line `.ips` Jetsam reports are parsed by `asmg audit`; reports never change a threshold.
