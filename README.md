# Apple Silicon Memory Governor

A zero-dependency Python 3.9+ governor for Apple Silicon unified-memory workloads. It records XNU compressor pressure, swap activity, wired memory, and Metal allocations, then applies conservative, identity-verified process-group controls.

## Empirical projection table

| Scenario | Wired | In use | Alloc | Projected |
| --- | ---: | ---: | ---: | ---: |
| Idle | 4.44 GiB | 0.92 GiB | 69.10 GiB | 72.62 GiB |
| 15 ms skew | 17.65 GiB | 53.03 GiB | 69.28 GiB | 69.28 GiB |
| Active peak | 67.23 GiB | 63.67 GiB | 69.34 GiB | 72.91 GiB |
| Post-inference driver-idle | 66.97 GiB | 0.90 GiB | 69.37 GiB | 73.87 GiB |

Naive addition can report 33.90 GiB for the skew sample and 135.44 GiB after inference. The projection avoids double counting. “Pages occupied by compressor” measured 15–22 GiB while an older metric reported 0.00 GiB.

```mermaid
flowchart LR
  P[vm_stat, sysctl, ioreg] --> T[Schema v2 telemetry]
  T --> Z[Debounced policy]
  Z --> S[State and history]
  Z --> G[Verified process groups]
  G --> A[SIGSTOP / SIGCONT / escalation]
  R[governed-run] --> L[Atomic lease]
  L --> Z
```

## Usage

```sh
PYTHONPATH=src python -m apple_silicon_memory_governor.cli status --json
PYTHONPATH=src python -m apple_silicon_memory_governor.cli guard --iterations 5 --interval 1.5
PYTHONPATH=src python -m apple_silicon_memory_governor.cli guard --apply          # runs until signalled
PYTHONPATH=src python -m apple_silicon_memory_governor.cli resume-all
PYTHONPATH=src python -m apple_silicon_memory_governor.runner --need-gb 4 -- python -c 'print("ok")'
```

Guard defaults to dry-run and reports `would_pause_pid` / `would_kill_pid`. `--apply` is required for signals. Without `--iterations` the guard runs until it receives a signal; pause decisions need three consecutive samples, so a bounded run shorter than three samples never acts. Wired and Metal pressure produces advisory yellow state and eviction requests. Compressor and swap pressure alone drive pause or kill zones. Low disk is advisory.

> **Upgrade from 0.1.0.** In 0.1.0, `guard --apply` could `SIGSTOP` a worker and never `SIGCONT` it: the process start time was parsed incorrectly, so the identity check before resume always failed. 0.1.1 fixes this and can still resume workers recorded by 0.1.0. If you ran 0.1.0 with `--apply`, upgrade and run `asmg resume-all` once.

## Safety model

- **Debounce without a climb requirement.** Three consecutive samples at or above the pause watermark pause one worker, including when pressure is steady. A further worker is paused only after the cooldown and only if pressure has climbed since the previous pause.
- **Write-ahead pause state.** The pause record (`pid`, `pgid`, full `lstart`, timestamp) is written with flock + temp file + `fsync` + rename before `SIGSTOP` is sent. If the write fails, nothing is stopped. If the signal fails, the record is rolled back.
- **Identity-checked resume.** A worker is resumed only if its `lstart` still matches. A dead or reused PID is dropped from the state and never signalled.
- **Always resumes.** One worker is resumed per tick once pressure has stayed below the resume watermark for three samples. No worker stays stopped longer than `max_pause_sec` (180 s) unless pressure is in the kill zone. In `--apply` mode the guard resumes everything on `SIGTERM`, `SIGINT`, `SIGHUP`, `SIGQUIT`, normal exit, an unhandled error, five consecutive failed steps, and at the next startup.
- **Protected processes.** Shells, terminals, ssh, and configured names or argument substrings are never signalled; a process group is signalled as a group only when every member is unprotected, otherwise only the single worker is.
- **Bounded termination.** In the kill zone one worker gets `SIGTERM`, then `SIGKILL` after `term_grace_sec`.

A guard killed with `SIGKILL`, or a power loss, cannot run its exit handler. Run it under a supervisor that restarts it (see `examples/launchagent.plist.example`); the restarted guard resumes what the previous one left stopped. `asmg resume-all` does the same by hand.

## Limitations

The deepest probes are macOS-specific. Linux and CI runs use defensive empty probes and are intended for policy and state testing. Process signalling requires appropriate permissions. Telemetry is sampled and can lag rapidly changing driver allocations.


## FAQ / Common Questions

### Why does macOS `vm_stat` `Pages wired down` drop to ~4 GiB when `llama-server` is idle?

The governor treats wired memory as a sampled component of a broader unified-memory projection. An idle driver or model can release wired pages while Metal allocations and historical pressure remain relevant, so a single `vm_stat` field is not a complete workload estimate. See the empirical projection table above and [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md).

### Why does `Pages occupied by compressor` return 0 on macOS?

The older metric can report zero even when compressor occupancy is present. This project reads the available compressor probes and records the discrepancy explicitly. The repository's sample measurements show 15–22 GiB from the newer probe while the older metric reports 0.00 GiB.

### How to run `llama-server` alongside ComfyUI-MPS without killing long coding sessions?

Use the governor in dry-run mode first, inspect `status --json`, then run the guarded workload through `runner` with a conservative `--need-gb` value. Enable signals only with `guard --apply` after reviewing the policy and protecting your coding process. The governor uses debounce, identity checks, cooldowns, and resume hysteresis instead of a wall-clock kill.

### How does this compare with naive `vm_stat` arithmetic or a wall-clock timeout?

| Approach | Limitation | Governor response |
| --- | --- | --- |
| Add `vm_stat` fields | Can double-count skewed samples and miss Metal allocations | Uses schema-v2 telemetry and a projection model |
| Read one compressor field | May show zero on macOS | Cross-checks available compressor probes |
| Wall-clock timeout | Ignores current pressure and workload identity | Debounced pressure zones with verified process groups |

- [Apple Silicon Media Arbiter](https://github.com/zhouyi-xiaoxiao/apple-silicon-media-arbiter) coordinates model and media workers using these signals.
- [Author and portfolio](https://zhouyixiaoxiao.com/) · [GitHub](https://github.com/zhouyi-xiaoxiao).
