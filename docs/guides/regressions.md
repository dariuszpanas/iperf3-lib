# Comparing saved plans for regressions

A trial at a steady 80 Mbps and a trial with one second at 32 Mbps followed
by three seconds at 96 Mbps both average 80 Mbps. At a 60 Mbps service
threshold the second trial spends 25% of measured time below the target.
A median alone would miss that change.

Use `compare_plan_reports` on two [saved sequential v2 plans](trials.md).
The comparison runs offline, validates both histories and leaves the original
results intact. It requires no libiperf installation or new traffic.

## Compare two reverse-client histories

This example expects at least three measured repetitions on each side. Each
reverse test must contain the client's receiver summary and at least two
measured aggregate receiver intervals. Choose the same endpoint identities,
test method and measurement settings for both plans.

```python
from pathlib import Path

from iperf3_lib.analysis import ComparisonPolicy
from iperf3_lib.plan_reports import loads_plan_report
from iperf3_lib.regressions import RegressionPolicy, compare_plan_reports

baseline = loads_plan_report(Path("baseline.json").read_bytes())
candidate = loads_plan_report(Path("candidate.json").read_bytes())
comparison = ComparisonPolicy("office-download", ("laptop", "lab-server"))
policy = RegressionPolicy(
    direction="server_to_client",
    observation="receiver",
    threshold_bps=60_000_000,
    minimum_valid_trials=3,
    minimum_intervals=2,
    max_throughput_drop=0.05,
    max_below_threshold_increase=0.02,
)
change = compare_plan_reports(
    baseline, candidate, policy=policy, comparison=comparison
)
print(change.outcome, change.reasons)
print(change.throughput_change_bps, change.relative_throughput_change)
print(change.below_threshold_fraction_change)
for side in (change.baseline, change.candidate):
    print(side.valid_trials, side.median_throughput_bps)
    print(side.below_threshold_seconds, side.measured_seconds, side.below_threshold_fraction)
    for trial in side.trials:
        print(trial.trial_id, trial.status, trial.exclusions)
        if trial.stability is not None:
            print(trial.stability.coverage, trial.stability.diagnostics)
for difference in change.setting_differences:
    print(difference.name, difference.baseline, difference.candidate)
print(change.compatibility.diagnostics)
```

For a forward client, use `direction="client_to_server"` and
`observation="sender"` when those are the recorded aggregate intervals.
Each call uses the same direction and observer for both signals. A terminal
receiver summary alone cannot establish receiver stability. Analyze each
direction of a bidirectional test in its own call.

## Read the decision

Changes are candidate minus baseline. The comparison uses
[canonical summary and interval analysis](analysis.md) on the same eligible
trials for both signals.

| Signal | Measurement | Regression rule in the example |
| --- | --- | --- |
| `throughput_regressed` | Median of trial rates, each calculated from endpoint bytes and measured seconds | Relative decrease exceeds 5% of the baseline median |
| `stability_regressed` | Total measured seconds with an interval-average rate strictly below 60 Mbps, divided by total measured seconds across trials | Fraction increases by more than two percentage points |

Every trial contributes one rate to its median. Longer intervals contribute
more time to the stability calculation. Exactly meeting the service threshold
counts as adequate. Both tolerances are inclusive fractions in `[0, 1]` and
default to zero. The defaults require three valid measured trials per history
and two measured intervals per trial. Set `minimum_intervals=1` only when a
single interval average is meaningful for your decision.

- `regression` means at least one tolerance was exceeded.
- `no_regression` means both changes stayed within tolerance. Both histories
  can still be below the service target. Check their absolute values.
- `inconclusive` withholds both changes and decisions as `None`. Inspect
  `reasons`, per-trial `exclusions`, coverage and compatibility diagnostics
  before using any remaining descriptive values.

Warm-up runs and explicitly omitted intervals contribute no measured time.
All declared runs stay visible, including failures, exceptions, cancellations
and unstarted trials. A failed warm-up, stopped plan or excluded measured
trial prevents a decision even if the minimum sample count is met. A zero
baseline median makes relative change unavailable. Zero measured bytes in a
candidate remain a valid observation.

Coverage must be complete. Unknown omissions, missing bytes, overlaps, gaps
and a truncated interval series prevent a decision. The selected aggregate
intervals must account for the summary's bytes and measured duration, and
match its start and end when recorded. Boundary checks use the standard
interval precision tolerance. A trial's evidence paths refer to its own
saved result. Trial IDs carry a `baseline:` or `candidate:` prefix so matching
IDs in two archives stay distinct.

## Account for settings

`ComparisonPolicy` records the experiment and endpoint identities. The
comparison checks native receipts against the admitted controls and compares
the observed settings across all completed measured trials. A shared mistake
in both runs, an unavailable required setting or a disagreement between
request and observation prevents a decision. Recorded differences remain
visible even when you allow a deliberate change.

For example, to compare two otherwise identical histories collected with
different traffic markings, replace the comparison policy and rerun the
offline calculation.

```python
from dataclasses import replace

marking_test = replace(
    comparison,
    allowed_differences={"tos": "Evaluate the new traffic marking"},
)
change = compare_plan_reports(
    baseline, candidate, policy=policy, comparison=marking_test
)
print(change.outcome, change.setting_differences)
```

An allowance cannot supply missing evidence, combine protocols or methods,
or turn a mix of settings within one history into repeated samples. Keep
concurrent plans, sweeps with distinct settings and adaptive experiments
separate. The function accepts only sequential v2 reports. Invalid histories
and malformed policies raise validation errors. Retain both input archives,
the two policies and the library version to reproduce a comparison.
