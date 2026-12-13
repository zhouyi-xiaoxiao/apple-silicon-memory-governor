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
