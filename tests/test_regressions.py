"""Offline comparisons retain complete histories and never promote missing observations."""

import json
from dataclasses import replace
from pathlib import Path

import pytest
from sweep_helpers import measured

from iperf3_lib.analysis import ComparisonPolicy
from iperf3_lib.artifacts import artifact_from_result
from iperf3_lib.config import ClientConfig, config_to_dict
from iperf3_lib.plan_execution import PlanExecutionResult, PlanTrialRecord
from iperf3_lib.plan_reports import dumps_plan_report, loads_plan_report, plan_report_from_execution
from iperf3_lib.regressions import RegressionPolicy, compare_plan_reports
from iperf3_lib.result import VerifiedSetting, result_from_iperf_json
from iperf3_lib.trials import PlanBudget, TrialException, TrialPolicy, prepare_trials

_CONFIG = ClientConfig("127.0.0.1", duration=4, rate=8_000, reverse=True)
_COMPARISON = ComparisonPolicy("lab", ("origin", "sink"))
_POLICY = RegressionPolicy("server_to_client", "receiver", 600)
_STEADY = ((1, 100), (3, 100))
_DIP = ((1, 40), (3, 120))


def _observed(spec, profile):
    """Supply aggregate receiver measurements as pairs of seconds and bytes per second."""
    raw = measured(spec).raw
    suffix = "_bidir_reverse" if spec.config.bidirectional else ""
    elapsed = count = 0
    raw["intervals"] = []
    for seconds, rate in profile:
        raw["intervals"].append(
            {
                f"sum{suffix}": {
                    "start": elapsed,
                    "end": elapsed + seconds,
                    "seconds": seconds,
                    "bytes": seconds * rate,
                    "bits_per_second": rate * 8,
                    "sender": False,
                    "omitted": False,
                }
            }
        )
        elapsed += seconds
        count += rate * seconds
    raw["end"][f"sum_received{suffix}"] = {
        "start": 0,
        "end": elapsed,
        "seconds": elapsed,
        "bytes": count,
        "bits_per_second": count * 8 / elapsed,
    }
    return result_from_iperf_json(raw)


def _history(*profiles, config=_CONFIG, warmups=0, fixture=None):
    """Archive a synthetic sequential v2 execution, optionally using a captured native result."""
    profiles = profiles or (_STEADY,) * 3
    plan = prepare_trials(
        config,
        budget=PlanBudget(None, None),
        policy=TrialPolicy(repetitions=len(profiles) - warmups, warmup_runs=warmups),
    )
    records = []
    for i, (spec, profile) in enumerate(zip(plan.trials, profiles, strict=True)):
        result = fixture or _observed(spec, profile)
        records.append(
            PlanTrialRecord(
                spec,
                "completed",
                artifact_from_result(result),
                started_at_seconds=i * 5,
                completed_at_seconds=i * 5 + 5,
                elapsed_seconds=5,
            )
        )
    seconds = len(records) * 5
    execution = PlanExecutionResult(plan, tuple(records), 0, seconds, seconds, 0)
    return plan_report_from_execution(execution)


def _compare(candidate, *, baseline=None, policy=_POLICY, comparison=_COMPARISON):
    return compare_plan_reports(
        baseline or _history(), candidate, policy=policy, comparison=comparison
    )


def test_stability_regression_despite_identical_medians_round_trips_without_mutation():
    """One slow second per four-second trial is a quarter of measured time."""
    archive = dumps_plan_report(_history(_STEADY, _DIP, _DIP, _DIP, warmups=1))
    candidate = loads_plan_report(archive)
    change = _compare(candidate)
    assert change.outcome == "regression"
    assert change.reasons == ("more_time_below_threshold",)
    assert not change.throughput_regressed and change.stability_regressed
    assert change.baseline.median_throughput_bps == change.candidate.median_throughput_bps == 800
    assert change.throughput_change_bps == change.relative_throughput_change == 0
    assert change.candidate.below_threshold_seconds == 3
    assert change.candidate.measured_seconds == 12
    assert change.below_threshold_fraction_change == 0.25
    assert change.candidate.valid_trials == 3
    assert change.candidate.trials[0].exclusions == ("warmup",)
    trial = change.candidate.trials[1]
    assert trial.trial_id == "candidate:default:measured:0"
    assert trial.stability.coverage.included_count == 2
    assert trial.stability.evidence[0].path == "/intervals/0"
    assert trial.throughput.evidence[0].path == "/flows/0/receiver/bytes"
    assert len(change.compatibility.fingerprints) == 6
    assert dumps_plan_report(candidate) == archive
    assert _compare(loads_plan_report(archive)) == change


def test_pool_measured_duration_across_trials_and_respect_threshold_equality():
    """Trial lengths affect time below threshold, while each trial counts once for the median."""
    candidate = _history(_DIP, ((3, 75), (3, 125)), _STEADY)
    change = _compare(candidate)
    assert change.candidate.measured_seconds == 14
    assert change.candidate.below_threshold_seconds == 1
    assert change.below_threshold_fraction_change == pytest.approx(1 / 14)
    assert change.candidate.median_throughput_bps == 800
    assert change.stability_regressed


def test_tolerances_inclusive_and_positive_to_zero_is_measurable():
    """A ten percent median drop and 25 percentage point increase meet exact limits."""
    policy = replace(_POLICY, max_throughput_drop=0.1, max_below_threshold_increase=0.25)
    candidate = _history(*(((1, 60), (3, 100)),) * 3)
    change = _compare(candidate, policy=policy)
    assert change.outcome == "no_regression"
    assert change.throughput_change_bps == -80
    assert change.relative_throughput_change == -0.1
    assert change.below_threshold_fraction_change == 0.25
    stricter = _compare(candidate, policy=replace(policy, max_throughput_drop=0.09))
    assert stricter.reasons == ("throughput_drop",)
    zero = _history(*(((1, 0), (3, 0)),) * 3)
    stopped = _compare(zero, policy=policy)
    assert stopped.throughput_regressed and stopped.stability_regressed
    assert stopped.relative_throughput_change == -1
    undefined = _compare(candidate, baseline=zero)
    assert undefined.outcome == "inconclusive" and "zero_baseline" in undefined.reasons
    assert undefined.relative_throughput_change is None


def test_exact_tolerances_for_repeating_decimal_rates_and_time_fractions():
    """Keep 90/100 at 10% and 13/30 minus 10/30 at 10 percentage points."""
    before = _history(*(((1, 100), (2, 0)),) * 3)
    after = _history(*(((1, 90), (2, 0)),) * 3)
    change = _compare(after, baseline=before, policy=replace(_POLICY, max_throughput_drop=0.1))
    assert change.relative_throughput_change == -0.1 and change.outcome == "no_regression"
    before = _history(*(((10, 40), (20, 130)),) * 3)
    after = _history(*(((13, 40), (17, 145)),) * 3)
    policy = replace(_POLICY, max_throughput_drop=1, max_below_threshold_increase=0.1)
    change = _compare(after, baseline=before, policy=policy)
    assert change.below_threshold_fraction_change == 0.1 and change.outcome == "no_regression"


@pytest.mark.parametrize("reverse", [False, True])
def test_native_client_receipts_use_the_matching_local_observation(reverse):
    """A one-interval policy accepts float duration precision on captured 3.22 clients."""
    mode = "reverse" if reverse else "forward"
    path = Path(__file__).parent / "fixtures" / "native" / "3.22" / f"tcp-{mode}-client.json"
    report = _history(
        _STEADY,
        fixture=result_from_iperf_json(json.loads(path.read_bytes())),
        config=ClientConfig("127.0.0.1", duration=1, parallel=2, rate=4_000_000, reverse=reverse),
    )
    policy = RegressionPolicy(
        "server_to_client" if reverse else "client_to_server",
        "receiver" if reverse else "sender",
        5_000_000,
        minimum_valid_trials=1,
        minimum_intervals=1,
    )
    change = _compare(report, baseline=report, policy=policy)
    assert change.outcome == "no_regression"
    assert change.candidate.median_throughput_bps > 8_000_000
    for incompatible in (
        replace(policy, minimum_intervals=2),
        replace(policy, observation="sender" if reverse else "receiver"),
        replace(policy, direction="client_to_server" if reverse else "server_to_client"),
    ):
        withheld = _compare(report, baseline=report, policy=incompatible)
        assert withheld.outcome == "inconclusive"
        assert withheld.candidate.valid_trials == 0
        assert withheld.candidate.below_threshold_fraction is None
        assert withheld.stability_regressed is None and withheld.throughput_regressed is None


def test_changed_verified_setting_retained_even_when_allowed():
    """An allowed difference remains traceable to each stored trial."""
    candidate = _history(config=replace(_CONFIG, tos=8))
    blocked = _compare(candidate)
    assert blocked.outcome == "inconclusive" and not blocked.compatibility.compatible
    (difference,) = blocked.setting_differences
    assert difference.name == "tos"
    assert difference.baseline["baseline:default:measured:0"] == 0
    assert difference.candidate["candidate:default:measured:0"] == 8
    comparison = replace(_COMPARISON, allowed_differences={"tos": "Test a new marking"})
    accepted = _compare(candidate, comparison=comparison)
    assert accepted.outcome == "no_regression"
    assert accepted.setting_differences == (difference,)
    comparison.allowed_differences.clear()
    assert accepted.compatibility.policy.allowed_differences["tos"] == "Test a new marking"


def test_methods_and_mixed_populations_are_never_pooled_by_overrides():
    """An experimental variable does not turn two methods or cells into replicates."""
    policy = replace(_COMPARISON, varying_fields=("method", "tos"))
    bidir = _history(config=replace(_CONFIG, reverse=False, bidirectional=True))
    mixed = _compare(bidir, comparison=policy)
    assert mixed.outcome == "inconclusive" and "mixed_method" in mixed.reasons
    assert mixed.candidate.valid_trials == 3
    candidate = _history()
    result = candidate.execution.trials[0].artifact.result
    result.execution.configuration.effective["tos"].value = 8
    result.raw["start"]["test_start"]["tos"] = 8
    mixed = _compare(candidate, comparison=policy)
    assert mixed.outcome == "inconclusive" and "candidate.mixed:tos" in mixed.reasons
    assert mixed.compatibility.compatible
    assert mixed.candidate.median_throughput_bps is None
    assert "mixed:tos" in mixed.candidate.trials[0].exclusions


def test_callback_streaming_and_nondefault_settings_require_observed_receipts():
    """The owned runner can enable JSON streaming without changing the original plan."""
    candidate = _history()
    for row in candidate.execution.trials:
        result = row.artifact.result
        requested = config_to_dict(replace(_CONFIG, json_stream=True))
        result.execution.configuration.requested = requested
        result.extensions["iperf3_lib.native_configuration"] = {"json_stream": {"value": True}}
        result.execution.configuration.effective["json_stream"] = VerifiedSetting(
            True, "verified", ["/extensions/iperf3_lib.native_configuration/json_stream/value"]
        )
    assert _compare(candidate, baseline=candidate).outcome == "no_regression"
    for row in candidate.execution.trials:
        row.artifact.result.execution.configuration.requested["no_delay"] = True
    mismatch = _compare(candidate, baseline=candidate)
    assert mismatch.outcome == "inconclusive"
    assert "request_plan_mismatch" in mismatch.candidate.trials[0].exclusions
    missing = _history(config=replace(_CONFIG, no_delay=True))
    unknown = _compare(missing, baseline=missing)
    assert "unverified:no_delay" in unknown.candidate.trials[0].exclusions
    assert unknown.outcome == "inconclusive"


def test_observed_default_change_is_reported_without_an_explicit_request():
    """An unrequested change in the native interval setting remains visible."""
    before, after = _history(), _history()
    for report, seconds in ((before, 1), (after, 2)):
        for row in report.execution.trials:
            result = row.artifact.result
            result.raw["start"]["test_start"]["interval"] = seconds
            result.execution.configuration.effective["interval_seconds"] = VerifiedSetting(
                seconds, "verified", ["/raw/start/test_start/interval"]
            )
    change = _compare(after, baseline=before)
    assert change.reasons == ("unmatched_setting:interval_seconds",)
    assert change.outcome == "inconclusive"
    assert change.setting_differences[0].name == "interval_seconds"
    for row in after.execution.trials:
        result = row.artifact.result
        result.extensions["example.receipt"] = {"control_keepalive": [14, 2, 3]}
        result.execution.configuration.effective["control_keepalive"] = VerifiedSetting(
            [14, 2, 3], "verified", ["/extensions/example.receipt/control_keepalive"]
        )
    archive = dumps_plan_report(after)
    difference = _compare(after, baseline=before).setting_differences[0]
    assert difference.name == "control_keepalive"
    difference.candidate["candidate:default:measured:0"][0] = 15
    assert dumps_plan_report(after) == archive


@pytest.mark.parametrize("missing", [True, False])
def test_same_missing_or_wrong_setting_on_both_sides_is_not_a_control(missing):
    """Cross-run equality cannot excuse a disagreement with the admitted configuration."""
    candidate = _history(config=replace(_CONFIG, tos=8))
    for row in candidate.execution.trials:
        result = row.artifact.result
        if missing:
            del result.execution.configuration.effective["tos"]
        else:
            result.execution.configuration.effective["tos"].value = 4
            result.raw["start"]["test_start"]["tos"] = 4
    change = _compare(
        candidate, baseline=candidate, comparison=replace(_COMPARISON, varying_fields=("tos",))
    )
    assert change.outcome == "inconclusive" and change.candidate.valid_trials == 0
    assert ("unverified:tos" if missing else "mismatch:tos") in change.candidate.trials[
        0
    ].exclusions


@pytest.mark.parametrize(
    "defect", ["truncated", "shifted", "gap", "unknown", "no_summary", "bytes"]
)
def test_censored_or_unavailable_measurement_withholds_both_decisions(defect):
    """Even a complete-looking contiguous fragment cannot certify a whole run."""
    candidate = _history(_STEADY, _STEADY, _STEADY, ((1, 100), (1, 100), (2, 100)))
    result = candidate.execution.trials[-1].artifact.result
    if defect == "truncated":
        result.intervals.pop()
    elif defect == "shifted":
        for interval in result.intervals:
            interval.start_seconds += 1
            interval.end_seconds += 1
    elif defect == "gap":
        result.intervals.pop(1)
    elif defect == "unknown":
        result.intervals[-1].omitted = None
    elif defect == "bytes":
        result.intervals[0].bytes = result.intervals[0].bits_per_second = 0
    else:
        result.flows[0].receiver.bytes = None
        result.end.sum_received.bytes = None
    change = _compare(candidate)
    trial = change.candidate.trials[-1]
    assert change.candidate.valid_trials == 3
    assert change.outcome == "inconclusive" and change.reasons == (
        "candidate.excluded_measurements",
    )
    assert change.throughput_change_bps is None and change.below_threshold_fraction_change is None
    if defect in ("truncated", "shifted", "bytes"):
        assert trial.stability.quality == "complete"
        assert trial.exclusions == ("intervals_censored",)
    elif defect == "no_summary":
        assert trial.exclusions == ("summary_unavailable",) and trial.throughput.diagnostics
    else:
        assert trial.exclusions == ("intervals_incomplete",) and trial.stability.diagnostics


@pytest.mark.parametrize("case", ["cancelled", "exception", "warmup_failure"])
def test_failures_and_unstarted_records_are_never_erased_by_three_good_trials(case):
    """A stopped, failed or partially completed plan cannot produce a clean comparison."""
    report = _history(*(_STEADY,) * 4, warmups=int(case == "warmup_failure"))
    records = list(report.execution.trials)
    index = 0 if case == "warmup_failure" else -1
    if case == "cancelled":
        records[index] = PlanTrialRecord(records[index].spec, "not_run", reason="cancelled")
    else:
        records[index] = replace(
            records[index],
            status="exception",
            artifact=None,
            exception=TrialException("OSError", "refused"),
        )
    execution = replace(
        report.execution,
        trials=tuple(records),
        stop_reason="cancelled" if case == "cancelled" else None,
    )
    change = _compare(plan_report_from_execution(execution))
    assert change.candidate.valid_trials == 3 and not change.candidate.execution_success
    assert change.candidate.stop_reason == execution.stop_reason
    assert change.candidate.trials[index].status == records[index].status
    assert change.candidate.trials[index].exclusions
    assert change.outcome == "inconclusive" and "candidate.execution_unsuccessful" in change.reasons
    assert change.relative_throughput_change is None


@pytest.mark.parametrize(
    "name,value",
    [
        ("direction", "reverse"),
        ("observation", "client"),
        ("threshold_bps", 0),
        ("threshold_bps", float("nan")),
        ("threshold_bps", True),
        ("minimum_valid_trials", False),
        ("minimum_valid_trials", 0),
        ("minimum_intervals", 0),
        ("max_throughput_drop", -0.1),
        ("max_below_threshold_increase", 1.01),
        ("max_below_threshold_increase", float("inf")),
    ],
)
def test_explicit_policy_rejects_invalid_limits(name, value):
    """Invalid selectors, minima and tolerances fail before any comparison."""
    with pytest.raises(ValueError, match=name):
        replace(_POLICY, **{name: value})


def test_minima_and_report_boundaries():
    """Require two supported histories, both explicit policies and adequate populations."""
    report = _history(_STEADY)
    change = _compare(report, baseline=report)
    assert change.reasons == (
        "baseline.insufficient_valid_trials",
        "candidate.insufficient_valid_trials",
    )
    assert change.outcome == "inconclusive" and change.stability_regressed is None
    with pytest.raises(ValueError, match="sequential"):
        _compare(report.execution)
    with pytest.raises(ValueError, match="explicit"):
        _compare(report, comparison=None)
    with pytest.raises(ValueError, match="schema_version"):
        _compare(replace(report, schema_version=3))


def test_empty_measured_populations_remain_inconclusive():
    """A fully cancelled plan records every declaration and supplies no samples."""
    execution = _history().execution
    unstarted = tuple(
        PlanTrialRecord(row.spec, "not_run", reason="cancelled") for row in execution.trials
    )
    archive = plan_report_from_execution(
        replace(execution, trials=unstarted, stop_reason="cancelled")
    )
    change = _compare(archive, baseline=archive)
    assert change.outcome == "inconclusive"
    assert not change.compatibility.compatible and not change.setting_differences
    assert change.candidate.valid_trials == 0
    assert (
        change.candidate.median_throughput_bps is change.candidate.below_threshold_fraction is None
    )
