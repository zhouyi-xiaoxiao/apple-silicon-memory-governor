# Architecture & Safety Model

## 1. Why `Pages wired down` Alone Fails on Apple Silicon

On Apple Silicon unified memory, Metal buffers allocated by large models (such as `llama-server` or diffusion backends) are lazily unwired by macOS when idle and re-wired immediately on the next compute submission.

Empirical observations on a 128 GiB Apple Silicon workstation with an ~81 GiB GGUF model loaded:

| Phase | `Pages wired down` | `IOAccelerator In use` | `IOAccelerator Alloc` | Naive `wired + idle` | Anti-skew `wired_projected_gb` |
|---|---:|---:|---:|---:|---:|
| Idle (unwired) | 4.44 GiB | 0.92 GiB | 69.10 GiB | 72.62 GiB | **72.62 GiB** |
| Mid-wiring (15 ms skew) | 17.65 GiB | 53.03 GiB | 69.28 GiB | 33.90 GiB (dip) | **69.28 GiB** |
| Active inference peak | 67.23 GiB | 63.67 GiB | 69.34 GiB | 72.91 GiB | **72.91 GiB** |
| Post-inference driver-idle | 66.97 GiB | 0.90 GiB | 69.37 GiB | 135.44 GiB (2x) | **73.87 GiB** |

Projected commitment formula:

```python
wired_projected_gb = max(
    wired_system_gb,
    gpu_alloc_gb,
    min(wired_system_gb + gpu_idle_gb, max(wired_system_gb, gpu_alloc_gb + min(wired_system_gb, 4.5))),
)
```

In addition, macOS `vm_stat` reports compressed pages under `"Pages occupied by compressor"` (querying `"Pages used by compressor"` silently returns zero).

## 2. Four Core Safety Invariants

1. **Wired/Metal never triggers pause or kill**: `gpu_alloc_gb` and `wired_projected_gb` only drive `YELLOW` advisory telemetry and admission budgeting. Process intervention (`ORANGE_PAUSE` / `RED_KILL`) is driven exclusively by sustained XNU compressor-segment (`vm.compressor.segment`), swap, and `kern.memorystatus_vm_pressure_level` (`1=NORMAL, 2=WARN, 4=CRITICAL`) pressure over 3 consecutive samples. The first pause does not require pressure to be rising; only cascading to a further worker does.
2. **Write-ahead durable pause & symmetric group resume**: Before sending `SIGSTOP`, the governor atomically writes `{pid, pgid, start_time, paused_at, group_stopped}` via a bounded `LOCK_NB` flock on a sidecar lock file + temporary file + `fsync` + `os.replace` + directory `fsync`. If persistence fails, no signal is sent; if the signal fails, the record is rolled back. On resume, `group_stopped` ensures symmetric `os.killpg(pgid, SIGCONT)` so child workers are never stranded in state `T`.
3. **Tri-state `LC_ALL=C` `lstart` identity verification & bounded pause**: `ps -o lstart=` prints five whitespace-separated tokens (`Sun Dec 13 01:27:04 2026`); the process snapshot is split into its fixed leading fields, those five tokens, and the remaining command name, which may itself contain spaces. `verified_lstart()` returns `True` (match after whitespace normalisation), `False` (dead or PID reused), or `None` (transient `ps` timeout). On `False` the record is dropped without signalling. On `None`, `guard_step` preserves the record for the next tick while fail-open shutdown handlers still send `SIGCONT`. `max_pause_sec` (default 180s) prevents indefinite freezes, including during telemetry blackouts.
4. **Fail-open recovery & `.ips` Jetsam filtering**: In `--apply` mode, `SIGTERM`, `SIGINT`, `SIGHUP`, `SIGQUIT`, `atexit`, loop exit, startup reconciliation, and 5 consecutive guard errors trigger `resume_all_paused()`. macOS two-line `.ips` Jetsam reports are parsed so per-process limits (such as Spotlight indexing) never tighten global memory thresholds.
