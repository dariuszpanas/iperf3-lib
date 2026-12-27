# Bounded parameter sweeps

Core sweeps are available in 0.3.0. The TCP buffer axis and recommendations
are unreleased. See [installation](../getting-started.md) for package setup.

A sweep runs a finite Cartesian product through the [sequential trial runner](trials.md).
It records every cell, warm-up, measured run, failure and unstarted trial. Cell
summaries describe receiver measurements; they do not select a winner or estimate
an optimum network capacity.

For a 0.4.0 experiment that selects and confirms offered UDP rates against
explicit receiver-loss criteria, see [adaptive UDP experiments](adaptive-udp.md).

## Admit the entire experiment

```python
from iperf3_lib.config import ClientConfig
from iperf3_lib.intent import RateIntent
from iperf3_lib.sweeps import SweepAxis, prepare_sweep, run_sweep
from iperf3_lib.trials import PlanBudget, TrialPolicy

prepared = prepare_sweep(
    ClientConfig("127.0.0.1", duration=1, blksize=4096),
    axes=(SweepAxis("parallel", (1, 2)),),
    rate_intent=RateIntent(aggregate_bps_per_direction=1_000_001),
    policy=TrialPolicy(repetitions=3, warmup_runs=1, pause_seconds=0.5),
    budget=PlanBudget(max_active_seconds=8, max_payload_bytes=1_000_001),
    order="randomized",
    seed=17,
)
print(prepared.plan.estimate)
print([cell.cell_id for cell in prepared.cells])
sweep = run_sweep(prepared, minimum_valid_trials=3)
```

The example admits eight one-second runs, including two warm-up runs. Allocation
is 1,000,001 bps for one stream and 500,000 bps per stream for two streams; the
second cell explicitly leaves one bps of the target unallocated. Seven pauses
request another 3.5 seconds. The estimate rounds total payload bytes upward.

Every axis needs a nonempty tuple of distinct values. The supported names are
`server`, `port`, `protocol`, `duration`, `parallel`, `omit`, `blksize`, `rate`,
`tos`, `method` and `socket_buffer_bytes` (TCP only, explicit positive byte counts).
Method values are `forward`, `reverse`, or `bidirectional`.
Protocol values are `tcp`, `udp`, or `sctp`; actual platform support still applies.
A `rate` axis cannot be combined with a base `RateIntent`.

Expanded native controls can be fixed in the base configuration; they do not
automatically become sweep axes. The finite active-time requirement excludes
count-terminated and unlimited-duration configurations with unknown time
estimates. Keep transport, payload and host controls consistent when defining
comparable cells.

The product size, repetitions and warm-ups must fit `TrialPolicy.max_trials`
(default 1,000) before expansion. Every combination must pass configuration and
rate validation before execution. Sweeps require a finite `max_active_seconds`.
Set `max_payload_bytes=None` explicitly to admit unknown or unlimited target
rates; those rates cannot satisfy a finite payload budget.

Budgets describe admitted requests, including native `omit` periods and both
traffic directions. They exclude network overhead and cannot enforce actual
traffic volume or cancel a blocking native call. `stop_after_elapsed_seconds`
stops admission between calls and clips intervening pauses; a running call may
finish after the limit. The runner uses one clock and pause policy across cells.

## Order and retained outcomes

Axis order and value order define stable IDs such as `cell-0000`. Randomization
shuffles whole cells, then runs each cell's warm-ups before its measured trials.
The seed and final order are retained; reading a report does not replay an RNG.
`order="declared"` uses declared Cartesian order and accepts no seed.

`PreparedSweep.cells` retains selected parameters, caller config, resolved native
config and trial IDs. All inputs are detached. `sweep.execution` is the common
`PlanResult`, retaining artifacts, exceptions, timings and unstarted reasons.
`stop_on_error=True` preserves the remaining trials as `not_run`; there are no
retries. These APIs preserve the existing non-reentrant native execution contract.

## Read observations and qualification separately

```python
for cell in sweep.cells:
    print(cell.cell_id, cell.execution_counts)
    for summary in cell.directions:
        print(summary.direction, summary.quality, summary.median_throughput_bps)
        for sample in summary.samples:
            print(sample.throughput_bps, sample.eligible_for_cell, sample.setting_checks)
```

Each sample uses `8 * receiver_bytes / measured_seconds`. Measured zero is a
valid sample. Warm-ups, unsuccessful execution, missing receiver bytes/time,
omitted summaries, and results with a different protocol or method have explicit
exclusions. Sender throughput is never substituted for missing receiver evidence.

A `SettingCheck` compares each declared axis to a verified native observation
with an actual raw or extension receipt. Rate intent also checks the resolved
native per-stream rate; aggregate intent verifies stream count. Missing receipts
produce `unknown`, and different values produce `mismatch`. A `None` axis value
requests a native default: `native_default` records its observed choice and
requires evidence. Caller settings and returned native settings remain distinct.

A successful run with the wrong or unknown setting retains its measured rate and
artifact, but its sample has `eligible_for_cell=False`. Such samples do not enter
the cell median or cross-cell comparison. The median uses only eligible measured
samples. Fewer than `minimum_valid_trials` produces `insufficient_data`; remaining
failures, exclusions or unqualified samples produce `partial`; otherwise quality
is `complete`. Execution success is independent of measurement qualification.

Forward, reverse and bidirectional cells remain separate methods. Bidirectional
cells have two separate receiver summaries. These populations are never combined.

## Compare cells only with an explicit policy

```python
from iperf3_lib.analysis import ComparisonPolicy
from iperf3_lib.sweeps import summarize_sweep

compared = summarize_sweep(
    sweep.prepared,
    sweep.execution,
    minimum_valid_trials=3,
    comparison_policy=ComparisonPolicy("stream-count", ("client", "server")),
)
for group in compared.comparisons:
    print(group.method, group.direction, group.quality, group.reasons)
```

Declared axes become recorded varying fields. Other settings and producer
provenance must satisfy the [analysis comparison policy](analysis.md), with any
allowed difference justified by a retained reason. Varying fields still need
actual observations; a group label does not establish comparability. Caller
`varying_fields` must be a subset of declared axes. `allowed_differences` cannot
override failed cell qualification. A group needs at least two cells with enough
eligible samples; one cell does not become a cross-cell comparison merely because
it has multiple repetitions. No comparison is added when policy is omitted.

Advanced controls fixed in the base configuration also follow the
[advanced comparison evidence rule](analysis.md#advanced-configuration-in-comparisons).
They do not become sweep axes. When activated by a nondefault request or named
policy field, each compared sample needs a verified native observation, even
when all requested values match. A cell can have valid measurements and
qualified axes while its cross-cell comparison is incompatible because a fixed
advanced setting lacks returned-value or getter evidence.

## Choose tested TCP settings

To find a small configuration that can sustain a particular load, hold the
aggregate offered rate constant as stream count changes. The following example
admits four cells, two one-second measurements per cell and 1,000,000 bytes
of target payload in total. Start a test server on the loopback interface first.

```python
from iperf3_lib.analysis import ComparisonPolicy
from iperf3_lib.config import ClientConfig
from iperf3_lib.intent import RateIntent
from iperf3_lib.sweeps import SweepAxis, prepare_sweep, run_sweep
from iperf3_lib.tcp_tuning import recommend_tcp_settings
from iperf3_lib.trials import PlanBudget, TrialPolicy

plan = prepare_sweep(
    ClientConfig("127.0.0.1", duration=1, blksize=4096),
    axes=(SweepAxis("parallel", (1, 2)), SweepAxis("socket_buffer_bytes", (8192, 16384))),
    rate_intent=RateIntent(aggregate_bps_per_direction=1_000_000),
    policy=TrialPolicy(repetitions=2, max_trials=8),
    budget=PlanBudget(max_active_seconds=8, max_payload_bytes=1_000_000),
    order="randomized",
    seed=31,
)
measurements = run_sweep(plan, minimum_valid_trials=2)
policy = ComparisonPolicy("tcp-tuning", ("client", "server"))
choice = recommend_tcp_settings(
    measurements, comparison=policy, best_fraction=0.95, preference="fewest_streams"
)
print(choice.quality, choice.reasons, choice.recommended_cell_id)
print(choice.best_median_bps, choice.qualifying_cell_ids)
for cell in choice.cells:
    print(cell.cell_id, cell.parallel, cell.socket_buffer_bytes, cell.median_throughput_bps)
    print(cell.exclusions)
    for sample in cell.samples:
        print(sample.trial_id, sample.throughput_bps, sample.eligible, sample.reasons)
        print(sample.verified_parallel, sample.verified_socket_buffer_bytes)
        print(sample.send_buffer_bytes, sample.receive_buffer_bytes)
        print(sample.local_cpu_percent, sample.remote_cpu_percent, sample.retransmits)
```

The offline selector accepts the buffer axis alone or with `parallel`. It
requires randomized order, finite active-time and payload budgets, and at
least two comparable cells. Each must meet `minimum_valid_trials` with a
floor of two eligible measurements. Use longer trials and more repetitions
before drawing conclusions on a variable network. For reverse traffic select
`direction="server_to_client"`. Analyze bidirectional traffic one way at a time.

The example keeps cells reaching at least 95% of the best eligible receiver
median. Choose `best_fraction` in `(0, 1]`. The default preference ranks by
fewest streams then smallest requested buffer. `"smallest_buffer"` reverses
that priority. A zero reference, an incomplete design or incompatible
evidence leaves the recommendation empty. Partial results can recommend
among qualified cells while retaining excluded samples and failed cells.
The choice applies only to the tested load and settings. It makes no host
changes and cannot establish maximum link capacity.

Each eligible sample has matching stream and socket buffer getters and
client JSON. The operating system can report larger local send and receive
buffers than requested. These readbacks describe the socket reported in
the client's `start` block. They do not establish memory use across streams
or the remote host's buffer sizes. A readback below the request or a
missing receipt disqualifies the sample. Some limits cause native failure
before a readback exists. Inspect `measurements.execution.trials` for the
original errors, unsupported features and unstarted runs. CPU and sender
retransmits are supporting observations and can be `None`.

## Save and validate a sweep report

```python
from pathlib import Path
from iperf3_lib.sweep_reports import (
    dumps_sweep_report, loads_sweep_report, report_from_sweep,
)

report = report_from_sweep(compared)
Path("sweep.json").write_text(dumps_sweep_report(report, indent=2), encoding="utf-8")
restored = loads_sweep_report(Path("sweep.json").read_text(encoding="utf-8"))
```

The `iperf3-lib.sweep` envelope uses schema version 1 and algorithm
`receiver-cell-median-v1` for ordinary sweeps, including fixed socket buffer
settings. Only the new buffer axis uses version 2 and `receiver-cell-buffer-v2`.
For a tuning experiment, save `report_from_sweep(measurements)` and pass the
restored `.result` to `recommend_tcp_settings` with the same policy, direction,
fraction and preference. Keep those choices alongside the archive.

Each version embeds the shared plan-result and compatibility
payloads, including every constituent versioned result artifact. It preserves
producer identity, namespaced extensions, recorded order, allocations, setting
checks, exclusions and medians.

Import validates the recorded version's selection and arithmetic against retained artifacts.
It rejects unknown keys, duplicate JSON keys, nonfinite numbers, changed samples,
missing eligible zero samples, contradictory qualifications and unsupported
versions. It neither runs native code nor invokes current analysis or parsing.
The v1 format was first published in 0.3.0. Changes to its interpretation
require a new schema version.
