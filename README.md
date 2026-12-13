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
PYTHONPATH=src python -m apple_silicon_memory_governor.cli guard --iterations 2 --interval 1.5
PYTHONPATH=src python -m apple_silicon_memory_governor.runner --need-gb 4 -- python -c 'print("ok")'
```

Guard defaults to dry-run. `--apply` is required for signals. Wired and Metal pressure produces advisory yellow state and eviction requests. Compressor and swap pressure alone drive pause or kill zones. Low disk is advisory.

## Safety model

Three-sample debounce, pause cooldown, climb checks, resume hysteresis, identity-checked `lstart`, protected basenames and arguments, group-wide safety scans, bounded termination escalation, atomic write-ahead state, and fail-open telemetry blackout handling are built into the library.

## Limitations

The deepest probes are macOS-specific. Linux and CI runs use defensive empty probes and are intended for policy and state testing. Process signalling requires appropriate permissions. Telemetry is sampled and can lag rapidly changing driver allocations.
