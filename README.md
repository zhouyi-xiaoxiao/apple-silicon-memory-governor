# Apple Silicon Memory Governor

A zero-dependency Python 3.9+ tool for Macs that run memory-hungry jobs next to each other. It reads compressor, swap, wired and Metal memory, tells you whether another job fits, and, if you allow it, pauses the largest batch process while memory is short and resumes it afterwards. If pausing does not help, it terminates a process.

Defaults are derived from the memory of your Mac. See [`docs/THRESHOLDS.md`](docs/THRESHOLDS.md) for the values and the reasons.

## Install

```sh
git clone https://github.com/zhouyi-xiaoxiao/apple-silicon-memory-governor
python3 -m venv asmg-env && . asmg-env/bin/activate
pip install ./apple-silicon-memory-governor
```

macOS ships a suitable `python3` with the Command Line Tools (3.9.6 on macOS 26.6).

## Use

Check that the probes work on your machine. This also pauses and resumes one process that it starts itself:

```sh
asmg selftest
```

Look at memory:

```sh
asmg status
asmg status --json
```

Ask whether a job fits, or start it only when it does:

```sh
asmg admit --need-gb 2
governed-run --need-gb 2 --wait-sec 60 -- python3 -c 'print("ok")'
```

Watch what the guard would do. This is a dry run and sends no signals; without `--iterations` it runs until you stop it:

```sh
asmg guard --iterations 5 --interval 1.5
```

Resume anything a guard left paused, and list memory-related system reports:

```sh
asmg resume-all
asmg audit
```

Let the guard act. It will send `SIGSTOP`, `SIGCONT` and, in the kill zone, `SIGTERM` and `SIGKILL` to your own processes, so read the safety model and watch a dry run first:

<!-- not run: sends real signals -->
```sh
asmg guard --apply
```

Change a threshold with an environment variable or a JSON file:

```sh
ASMG_MAX_PAUSE_SEC=60 asmg status --json
echo '{"max_pause_sec": 60, "protected_basenames": ["my-trainer"]}' > asmg.json
asmg status --json --config asmg.json
```

## Admission

A job is admitted when

```
memory in use + memory promised to other governed jobs + --need-gb  <=  admission limit
```

and no pause or kill line is reached, no swap-in storm is seen, and the kernel does not report `CRITICAL`. The limit is 1.48 × physical memory (190 GB on a 128 GB Mac, 23.75 GB on a 16 GB one), less if the disk cannot hold that much swap.

Memory in use is `effective_committed_gb`: wired, anonymous, compressed and swapped memory, plus idle GPU memory that no process is charged for (`gpu_idle_mapped_gb`), such as a model mapped from its file. File cache is not counted. It is an estimate; [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) shows how it is made.

| | `asmg admit` | `governed-run` |
| --- | --- | --- |
| waits for room | `--wait-sec`, default 0 | `--wait-sec`, default 1800 |
| fits | exit 0 | runs the command, returns its exit code |
| does not fit when the wait ends | exit 1 | exit 75, command not started |
| with `--on-timeout run` | exit 0, `"forced": true` | runs the command anyway and says so |

A request larger than the limit, or telemetry that cannot be read three times in a row, is answered at once instead of after the full wait. `governed-run` keeps its request reserved while the command runs, minus the memory already charged to the command and its process group, so two jobs started together cannot both be promised the last free memory.

> **Changed in 0.2.0.** Up to 0.1.1 `--need-gb` was accepted but never used: `asmg admit --need-gb 500` answered yes on any Mac outside the kill zone, and `governed-run` started the command after 30 to 60 minutes no matter what. To get that last part back, use `--on-timeout run`.

## What a reading looks like

`asmg status --json` on a MacBook Pro with M5 Max and 128 GB, macOS 26.6, 2026-12-24:

```json
{
  "anonymous_gb": 77.51,
  "compressor_gb": 21.57,
  "compressor_pct_source": "segments",
  "compressor_segment_pct": 15.95,
  "compressor_segment_total": 401350.0,
  "disk_free_gb": 1660.17,
  "effective_committed_gb": 131.19,
  "gpu_alloc_gb": 79.2,
  "gpu_idle_mapped_gb": 19.6,
  "gpu_in_use_gb": 1.76,
  "gpu_valid": true,
  "headroom_gb": 58.81,
  "loop_stall_sec": 0.0,
  "physical_memory_gb": 128.0,
  "pool_cap_gb": 190.0,
  "pressure_zone": "GREEN",
  "sample_seq": 0,
  "schema_version": 2,
  "swap_used_gb": 0.96,
  "swapfile_count": 2,
  "swapins_per_sec": 0.0,
  "swapouts_per_sec": 0.0,
  "telemetry_valid": true,
  "thresholds": {
    "available_swap_gb": 1661.13,
    "evict_wired_gb": 102.0,
    "kill_seg_pct": 90.0,
    "kill_swap_gb": 70.0,
    "min_disk_free_gb": 35.0,
    "min_worker_rss_gb": 4.0,
    "pause_seg_pct": 82.0,
    "pause_swap_gb": 62.0,
    "physical_memory_gb": 128.0,
    "pool_cap_gb": 190.0,
    "resume_seg_pct": 74.0,
    "resume_swap_gb": 56.0,
    "storm_pauses": false,
    "storm_samples": 5,
    "swap_needs_pressure": false,
    "thrash_swapins_per_sec": 3500.0,
    "wired_warn_gb": 94.0
  },
  "ts_epoch": 1798112188.07,
  "vm_pressure": "NORMAL",
  "vm_pressure_level": 1,
  "wired_metal_gb": 83.7,
  "wired_projected_gb": 83.7,
  "wired_system_gb": 11.56
}
```

`thresholds` has four more entries since this sample was taken: `swap_kill_delay_sec`, `max_pause_sec`, `pause_climb_seg_delta` and `pause_climb_swap_delta`.

A local model server and a Python job held GPU memory at the time, both idle. The sample shows why `Pages wired down` alone misleads: the GPU driver had allocated far more than was wired, and macOS wires it again as soon as a model is used. `wired_projected_gb` is the estimate for that moment.

| Same machine and day, GPU idle | Wired | GPU in use | GPU allocated | Projected |
| --- | ---: | ---: | ---: | ---: |
| only the model server, first reading | 9.11 GB | 0.96 GB | 57.93 GB | 62.43 GB |
| 13 minutes later | 9.54 GB | 0.63 GB | 57.40 GB | 61.90 GB |
| 22 minutes later | 9.51 GB | 0.68 GB | 57.41 GB | 61.91 GB |
| 4 hours later, with the Python job (the sample above) | 11.56 GB | 1.76 GB | 79.20 GB | 83.70 GB |

Earlier versions of this file also listed readings during and right after inference. No recording of them could be found, so they were removed.

## Zones

| Zone | Reached by | Effect with `--apply` |
| --- | --- | --- |
| `GREEN` | none of the below | paused workers are resumed, one at a time, once below the resume lines |
| `YELLOW` | wired projection or free disk past its line; on smaller Macs also swap past a line while the kernel reports no pressure | advice only: nothing is paused, resuming goes on |
| `ORANGE_PAUSE` | compressor or swap past the pause line; on smaller Macs also a swap-in storm | after three samples, pause one worker |
| `RED_KILL` | compressor or swap past the kill line | after three samples, or at once if the compressor is past 94 %, terminate one worker; on smaller Macs swap alone does so only 20 s after the first pause |
| `BLACKOUT` | telemetry could not be read | nothing new is paused; the time limit on pauses still applies |

On a small Mac the pause and kill lines for swap are close together (12 and 13.55 GB with 16 GB of memory), and a job that grows by 1 GB/s is past both before a pause can work. So the guard pauses first and gives that 20 s (`swap_kill_delay_sec`). If swap is still past the kill line then and the kernel still reports `CRITICAL`, a worker is terminated. The compressor lines do not wait, and neither does swap while free disk space is below `min_disk_free_gb`: then a worker can be terminated a few seconds after the first pause, or before any. On a 16 GB Mac that is the case when swap in use plus free space is below about 24 GB.

A swap-in storm is 3,500 or more pages per second read back from swap for five samples in a row while the kernel reports `WARN` or `CRITICAL`. It never kills. On Macs of about 83 GB and more it is only reported, so a 128 GB Mac behaves as it did with 0.1.1. The exception is a disk with little room (on a 128 GB Mac, swap in use plus free space below about 78 GB): then the lines are lower and the rules for smaller Macs apply at any size.

A worker is a process of yours that was started with `governed-run`, or that uses more than a minimum of memory (an eighth of physical memory, between 1.5 and 4 GB), and that is not protected. Jobs started with `governed-run` are chosen first; if such a job is a shell script, the large processes it started are. If there are none, `guard --apply` can stop a large process that has nothing to do with your jobs, such as a development server or a virtual machine; list what must never be touched in `protected_basenames`. With `min_worker_rss_gb` set to a size no process reaches, such as 9999, the guard touches nothing but commands started with `governed-run`.

## Safety model

- **Protected processes.** These are never signalled, even when one of them is what fills the memory; the guard then picks the next large process:
  - by name: `zsh`, `bash`, `sh`, `dash`, `ksh`, `csh`, `tcsh`, `fish`, `tmux`, `screen`, `ssh`, `sshd`, `launchd`, `loginwindow`, `windowserver`, `caffeinate`, `claude`, `codex`, `apple-silicon-memory-governor`
  - by any of these anywhere in the command line: `/applications/`, `/system/`, `/usr/libexec/`, `/usr/sbin/`, `comfyui`, `audio_worker`, `language_server`, `memory-governor`
  - whatever you add in the config file with `protected_basenames` and `protected_arg_substrings`. The built-in entries cannot be removed there.

  Upper and lower case count as the same. This goes by the name and arguments that `ps` shows, so a program that changes its own title is judged by that title. A process for which `ps` gives no answer counts as protected. A process group is signalled as a group only when every member is unprotected; otherwise only the worker itself is.
- **Identity checks.** A process is signalled only if its start time still matches the one recorded, including just before `SIGKILL`. A PID that was reused is left alone.
- **The record is written first.** The pause record is on disk before `SIGSTOP` is sent. If it cannot be written, nothing is stopped.
- **Pauses end.** Once pressure has been low for three samples, workers are resumed one at a time, 5 s or more apart. No worker stays stopped longer than `max_pause_sec` (180 s) unless pressure is in the kill zone; there it is the first to be terminated. With `--apply`, the guard resumes everything on `SIGTERM`, `SIGINT`, `SIGHUP`, `SIGQUIT`, normal exit, an unhandled error, five failed steps in a row, and at the next start. If a paused worker dies, the rest of its group is still resumed.
- **One guard at a time.** A second `asmg guard --apply` on the same state directory exits with code 3.
- **Bounded termination.** In the kill zone one worker gets `SIGTERM`, then `SIGKILL` after `term_grace_sec`.

A guard that is killed with `SIGKILL` or suspended with Ctrl-Z cannot resume anything, and what it paused stays stopped until `asmg guard --apply` or `asmg resume-all` runs with the same state directory. Run it under a supervisor that restarts it (`examples/launchagent.plist.example` does a dry run; change `--dry-run` to `--apply`).

## Limitations

- Thresholds were checked against readings from a 128 GB and a 16 GB Mac, neither of which was out of memory at the time. Other sizes follow the same rules but have not been measured.
- `Pages wired down`, compressor and GPU figures come from `vm_stat`, `sysctl` and `ioreg`. The compressor names were read on macOS 26.6 and 27.2.1; the names from Apple's published XNU source are tried as well, but have not been tested on an older system. `asmg selftest` tells you if one is missing.
- `vm_stat`, `sysctl`, `ioreg` and `ps` each get 2 seconds to answer. On a Mac that has already ground to a halt they may not: listing all processes once took 27 s on the overloaded M5 Max. The guard then stops nothing in that sample and tries again in the next one, so it is a tool for staying out of that state, not for getting out of it.
- On the same machine renaming one small file once took 343 s, while `ps`, `vm_stat` and reading files still worked. During such a stall the guard resumes and terminates workers but pauses none, because the pause record has to be on disk first. Its output then says `disk_stalled`, and samples are missing from `live_memory.json` and `telemetry-history.jsonl`.
- Resident size, which decides who counts as a worker, leaves out memory that is compressed, swapped out or held in GPU buffers: a test process with a 4 GB Metal buffer showed 0.01 GB. A job started with `governed-run` is a worker whatever its size.
- A governed job that maps its model from a file is counted twice while it runs, so another job may be refused although it would fit. With a 4 GB file and `--need-gb 5`, memory in use rose by 4.1 GB while 4.7 GB stayed reserved. For a buffer allocated by Metal the reservation shrinks as it should (1.0 GB left).
- If a paused worker is the foreground job of a terminal, the shell takes the terminal back. Once resumed, the job goes on in the background and stops again when it reads from the terminal; type `fg`. Jobs started with `governed-run` have a session of their own and are not affected.
- On Linux only the policy, state and process code runs. There is no telemetry, so `asmg admit` answers no.

## More

- [`docs/THRESHOLDS.md`](docs/THRESHOLDS.md): defaults per memory size, reasons, every setting
- [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md): projection formula and safety invariants
- [`CHANGELOG.md`](CHANGELOG.md)
- [Apple Silicon Media Arbiter](https://github.com/zhouyi-xiaoxiao/apple-silicon-media-arbiter) coordinates model and media workers using these signals.
- [Author and portfolio](https://zhouyixiaoxiao.com/) · [GitHub](https://github.com/zhouyi-xiaoxiao)
