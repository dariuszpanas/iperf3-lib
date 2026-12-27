# Isolated worker measurements

[Issue #150](https://github.com/dariuszpanas/iperf3-lib/issues/150) asks how
much time a short test spends launching a process, delivering frames and
cleaning up. The benchmark runs from a source checkout on Linux with procfs.
It leaves the library, worker protocol, parent-death guard and cleanup
deadlines unchanged.

## Reproduce the measurements

Use a quiet machine. From the repository root, run the scripted workload
without installing libiperf.

```sh
uv run --frozen python -m scripts.benchmark_workers --workload scripted \
    --widths 1 4 --warmup 2 --repeat 10 > scripted.json
```

To reproduce the isolated Docker runs, start with a clean committed checkout
and use the same Python image for both native versions.

```sh
set -eu
for v in 3.22 3.19.1; do
    img=iperf3-lib-worker-profile:py312-$v
    make docker-build PYTHON_BASE=python:3.12-slim IPERF3_VERSION=$v DOCKER_IMAGE=$img
    timeout 300 docker run --rm --network none "$img" python -m scripts.benchmark_workers \
        --workload loopback --widths 1 4 --warmup 2 --repeat 10 > "loopback-$v.json"
done
timeout 300 docker run --rm --network none iperf3-lib-worker-profile:py312-3.22 \
    python -m scripts.benchmark_workers --workload scripted \
    --widths 1 4 --warmup 2 --repeat 10 > scripted-3.22.json
```

Each invocation writes a single JSON report. Keep it with the checkout
revision. Each case retains every batch, marks warm-ups and summarizes only
measured workers. A width of four gives 40 observations per role across ten
measured batches. Workers in the same batch share a machine and scheduling
conditions. The median and nearest-rank p95 describe this run. With ten
observations p95 is the maximum.

## What runs

- **Scripted** launches one child per slot using real request and response
  pipes. The child arms the Linux lifetime guard before package imports.
  It sends a ready frame, stays quiet, then completes or exits with code 17
  without a terminal frame. The cancellation case interrupts a quiet child.
  The synthetic result exercises the protocol and has no network meaning.
- **Loopback** runs one independent server and client per slot. Each server
  binds to 127.0.0.1 on its own port. The parent checks for a listener
  separately from process readiness. Clients request 500,000 bps TCP, 4,096
  byte blocks and 250 ms intervals. The one-second completion case requires
  positive receiver bytes. Cancellation waits for an interval with positive
  bytes from **every** client before interrupting the 30-second requests.
  The failure case verifies rejection by a 100,000 bps server limit. That
  application-level error can still have a clean protocol shutdown.

The parent verifies process exit and closed pipes without calling `poll` or
`wait` on the worker. Each original PID and birth time must disappear. Each
batch must leave the parent's descriptor targets unchanged and no direct
children across its threads. Every native port must lose its listener and
allow a new bind. The report retains before and after resource counts, RSS,
parent CPU time, exit codes and per-endpoint outcomes. Parent CPU includes
the probes and checks for listener readiness and release. The benchmark
fails if a required observation or cleanup check is missing.

## How to interpret the timers

All timestamps use the host monotonic clock. Each worker's data is under
`cases[].batches[].workers[]`. A case's `summary` separates clients from
servers and records observed and missing counts for each metric.

| Metric | Observed interval |
| --- | --- |
| `spawn_ms` | Time inside the parent process creation call |
| `launch_to_ready_ms` | From just before process creation through validation of the ready frame |
| `ready_delivery_ms` | Scripted child just before encoding ready through parent validation, including scheduling and pipe reads |
| `last_frame_to_eof_ms` | Last validated frame through the reader's first empty pipe read |
| `terminal_to_reap_ms` | Validated terminal receipt through the supervisor recording that it consumed the exit status |
| `cancel_to_reap_ms` | Cancellation request reaching the execution control through supervisor reaping |
| `eof_to_reap_ms` | Signed difference between independent reader and supervisor observations |

The supervisor can observe exit before the reader sees EOF or even before
it processes the final frame. Negative differences preserve that ordering.
An interrupted reader may never observe EOF. Missing intervals stay null.
On an abrupt scripted exit the last frame is ready, so its time to EOF
includes the deliberate quiet period. Use the completed case to study
terminal delivery. None of these probes measures the instant of kernel exit.

For scripted runs the common quiet window starts at the last validated
ready frame and ends at the earliest scripted ready send plus the requested
idle duration (300 ms by default). Increase `--idle-ms` if launch skew
leaves no shared window. The three idle counters measure read retries after
EAGAIN, natural supervisor checks and empty inbox timeouts in this window.
Rates divide those counts by the observed window for each worker. They
describe library activity. Kernel context switches are outside the probe. The
nominal waits in this revision are 20 ms for the pipe reader and supervisor
and 50 ms for the inbox. Scheduling and work between waits affect the
observed rates and delivery latency.

## Local measurements

The following runs used CPython 3.12.16 on x86-64 Linux 6.6.87.2 under
WSL2 with glibc 2.41 and six CPUs available to Docker. The checkout was
based on `a0874b2`, with package metadata 0.4.2 and IPC protocol 1.
The scripted run used the 3.22 image with no native calls. Each row uses
two warm-up batches and ten measured batches. Timing pairs are median / p95
in milliseconds. These are local observations without CI performance limits.

### Scripted completion

| Workers | Spawn | Launch to ready | Ready delivery | Terminal to EOF | Terminal to reap |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 0.43 / 0.46 | 121.78 / 123.12 | 7.05 / 16.95 | 20.18 / 20.34 | 19.88 / 20.47 |
| 4 | 1.38 / 2.75 | 124.02 / 144.93 | 11.25 / 19.95 | 20.16 / 20.86 | 19.54 / 38.37 |

Across completion batches the total observed idle checks divided by total
quiet seconds rose from 113.5/s to 457.7/s. Median per-worker rates for
reader retries, supervisor checks and inbox timeouts were 47.6, 48.3 and
17.1 per second at width one, and 48.6, 47.1 and 18.1 at width four.
The supervisor reported reap before the reader observed EOF for 38 of 50
completed workers.

Quiet cancellation to reap took 3.36 / 3.48 ms at width one and
7.95 / 8.48 ms at width four. Three of 40 cancelled workers at width
four had no observed EOF. For abrupt exit the signed EOF-to-reap
differences were −0.12 / 18.92 ms and −0.37 / 0.41 ms, respectively.

### Loopback results

The first three timing columns cover successful runs. The last column
covers clients cancelled during traffic. Their servers settle independently.
Each pair runs in two processes.

| libiperf | Pairs | Role | Launch to ready | Terminal to EOF | Terminal to reap | Cancel to reap |
| --- | ---: | --- | ---: | ---: | ---: | ---: |
| 3.19.1 | 1 | Client | 142.02 / 142.35 | 0.02 / 0.03 | 18.40 / 37.28 | 3.40 / 8.45 |
| 3.19.1 | 1 | Server | 141.73 / 142.26 | 0.04 / 0.09 | 9.01 / 19.16 | — |
| 3.19.1 | 4 | Client | 145.31 / 187.57 | 0.02 / 0.05 | 19.37 / 40.34 | 7.86 / 32.84 |
| 3.19.1 | 4 | Server | 147.61 / 211.97 | 0.03 / 0.19 | 18.33 / 34.99 | — |
| 3.22 | 1 | Client | 131.92 / 142.16 | 0.02 / 0.04 | 19.09 / 19.41 | 3.36 / 7.40 |
| 3.22 | 1 | Server | 121.64 / 121.78 | 0.03 / 0.04 | 18.35 / 20.79 | — |
| 3.22 | 4 | Client | 126.78 / 149.19 | 0.02 / 0.70 | 18.76 / 36.19 | 7.73 / 8.60 |
| 3.22 | 4 | Server | 143.13 / 146.43 | 0.04 / 0.16 | 18.64 / 36.66 | — |

With a native bitrate rejection the client terminal-to-reap times at
one and four pairs were 19.28 / 19.49 and 21.30 / 40.93 ms on 3.19.1,
and 20.00 / 21.11 and 20.32 / 41.56 ms on 3.22. At four pairs the
reader missed EOF on 6 of 40 cancelled clients on 3.19.1 and 1 of 40
on 3.22. The supervisor recorded every reap.

The first pass covered 180 scripted children and 720 native workers
including warm-ups. All 360 server ports allowed rebinding. The parent
had six descriptors and zero direct children at each batch boundary.
Sampled parent RSS ranged from 34,188 to 39,368 KiB across the three
invocations. These short samples do not establish long-run memory trends.

### Check the slow samples

In the first four-pair cancellation run on 3.19.1, the slowest four
client launches occurred in the same batch. Client launch-to-ready p95
was 410.89 ms. Repeating the loopback command with `--widths 4` only,
first on 3.19.1 and then on 3.22, gave 191.52 and 184.85 ms respectively.
Cancellation-to-reap p95 was 8.65 and 8.45 ms. All 576 additional
workers were reaped and all 288 ports could be rebound. The large
first-pass delay did not reproduce consistently enough to attribute
it to a particular native version.

### What to investigate next

1. **Measure startup by phase.** Across successful loopback clients the
   median launch-to-ready delay was 127–145 ms, while process creation
   itself took under 2 ms at the median. Even scripted children spent about
   108 ms between process creation returning and the ready send, calculated
   per worker before taking the median. Split interpreter startup, imports,
   native loading and configuration before changing the worker model.
2. **Evaluate readiness-driven pipe reads under load.** The scripted
   ready delivery p95 approached one 20 ms reader wait at width four, and
   the number of checks scaled with worker count. Compare a blocking
   readiness notification with the current loop on CPU and tail delay.
   Account for cancellation and inherited open writers in any prototype.
3. **Keep the existing cleanup bounds.** Completed native terminal-to-EOF
   medians were under 0.05 ms. The supervisor often recorded reap later.
   Avoid shortening grace periods based on these observations. Keep
   per-run isolation and the parent-death guard in future experiments.
