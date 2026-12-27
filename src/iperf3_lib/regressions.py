"""Offline regression signals from two homogeneous sequential plan histories."""

from __future__ import annotations

import math
import statistics
from collections.abc import Iterator
from dataclasses import dataclass, replace
from fractions import Fraction
from typing import Literal

from .analysis import (
    AnalysisTrial,
    ComparisonPolicy,
    CompatibilityAnalysis,
    Direction,
    IntervalPolicy,
    Observation,
    Selection,
    StabilityAnalysis,
    ThroughputAnalysis,
    _rate_intent,
    check_compatibility,
    interval_stability,
    summary_throughput,
)
from .config import config_from_dict, config_to_dict
from .plan_execution import PlanExecutionReport, PlanTrialRecord
from .plan_reports import plan_report_to_dict
from .result import IntervalStats, Result
from .trials import _seconds


@dataclass(frozen=True)
class RegressionPolicy:
    """One aggregate endpoint and the maximum tolerated drop and time-fraction increase."""

    direction: Direction
    observation: Observation
    threshold_bps: float
    minimum_valid_trials: int = 3
    minimum_intervals: int = 2
    max_throughput_drop: float = 0.0
    max_below_threshold_increase: float = 0.0

    def __post_init__(self) -> None:
        """Require an explicit service threshold and finite fractions between zero and one."""
        Selection(self.direction, self.observation)
        IntervalPolicy(minimum_intervals=self.minimum_intervals)
        if type(self.minimum_valid_trials) is not int or self.minimum_valid_trials < 1:
            raise ValueError("minimum_valid_trials must be a positive integer")
        _seconds(self.threshold_bps, "threshold_bps")
        if self.threshold_bps == 0:
            raise ValueError("threshold_bps must be positive")
        for name in ("max_throughput_drop", "max_below_threshold_increase"):
            value = getattr(self, name)
            _seconds(value, name)
            if value > 1:
                raise ValueError(f"{name} must be at most one")


@dataclass(frozen=True)
class RegressionTrial:
    """A namespaced trial ID scopes both analyses' evidence paths to its saved result."""

    trial_id: str
    phase: str
    status: str
    exclusions: tuple[str, ...]
    throughput: ThroughputAnalysis | None = None
    stability: StabilityAnalysis | None = None


@dataclass(frozen=True)
class RegressionPopulation:
    """Descriptive statistics over trials eligible for both measurements."""

    trials: tuple[RegressionTrial, ...]
    execution_success: bool
    stop_reason: str | None
    valid_trials: int
    median_throughput_bps: float | None
    measured_seconds: float
    below_threshold_seconds: float
    below_threshold_fraction: float | None


@dataclass(frozen=True)
class SettingDifference:
    """Observed values keyed by namespaced trial ID, with missing observations left null."""

    name: str
    baseline: dict[str, object]
    candidate: dict[str, object]


@dataclass(frozen=True)
class RegressionComparison:
    """Candidate minus baseline, with decisions withheld for inadequate evidence."""

    policy: RegressionPolicy
    baseline: RegressionPopulation
    candidate: RegressionPopulation
    compatibility: CompatibilityAnalysis
    setting_differences: tuple[SettingDifference, ...]
    outcome: Literal["regression", "no_regression", "inconclusive"]
    reasons: tuple[str, ...]
    throughput_change_bps: float | None = None
    relative_throughput_change: float | None = None
    below_threshold_fraction_change: float | None = None
    throughput_regressed: bool | None = None
    stability_regressed: bool | None = None


def _control_exclusions(record: PlanTrialRecord, result: Result) -> list[str]:
    """A shared configuration error must not become a compatible experiment."""
    execution = result.execution
    assert execution is not None  # validated sequential v2 history
    config = record.spec.resolved_config
    method = "bidirectional" if config.bidirectional else "reverse" if config.reverse else "forward"
    reasons = []
    if execution.method != method or result.protocol != config.protocol:
        reasons.append("method_or_protocol_mismatch")
    if result.reporting_role != "client":
        reasons.append("unverified_client_role")

    # The owned runner enables streaming for callbacks even when the caller
    # did not ask for it. Native defaults are checked across runs separately.
    requested = execution.configuration.requested
    if requested is not None:
        if requested.get("json_stream") is True:
            config = replace(config, json_stream=True)
        if config_from_dict(requested) != config:
            reasons.append("request_plan_mismatch")
    intent = record.spec.rate_intent
    if _rate_intent(result).get("target_bps") != (
        intent.aggregate_bps_per_direction if intent else None
    ):
        reasons.append("rate_intent_mismatch")
    for name, wanted in config_to_dict(config, compact=True).items():
        if wanted is None:
            continue
        setting = execution.configuration.effective.get(name)
        if setting is None or setting.state != "verified":
            if name not in ("mptcp", "json_stream") or wanted:
                reasons.append(f"unverified:{name}")
        elif setting.value != wanted:
            reasons.append(f"mismatch:{name}")
    if any(
        item.code in ("configuration.difference", "configuration.conflict")
        for item in result.diagnostics
    ):
        reasons.append("configuration_conflict")
    return reasons


def _selected_intervals(result: Result, stability: StabilityAnalysis) -> Iterator[IntervalStats]:
    """Use canonical eligibility and time order, including each original index."""
    for ref in stability.evidence:
        yield result.intervals[int(ref.path.rsplit("/", 1)[1])]


def _covers_summary(
    result: Result, summary: ThroughputAnalysis, stability: StabilityAnalysis
) -> bool:
    """Reject a contiguous prefix or suffix that looks complete within its own span."""
    assert summary.measured_seconds is not None
    coverage = stability.coverage
    tolerance = stability.policy.time_tolerance_seconds
    if coverage.observed_span_seconds is None or not math.isclose(
        coverage.observed_span_seconds, summary.measured_seconds, rel_tol=1e-9, abs_tol=tolerance
    ):
        return False
    flow = next(flow for flow in result.flows if flow.direction == summary.direction)
    stats = getattr(flow, summary.observation)
    intervals = _selected_intervals(result, stability)
    first = last = next(intervals)
    count = first.bytes
    assert count is not None
    for last in intervals:
        assert last.bytes is not None
        count += last.bytes
    if count != summary.bytes:
        return False
    return all(
        bound is None
        or (edge is not None and math.isclose(bound, edge, rel_tol=1e-9, abs_tol=tolerance))
        for bound, edge in (
            (stats.start_seconds, first.start_seconds),
            (stats.end_seconds, last.end_seconds),
        )
    )


def _measure(
    report: PlanExecutionReport,
    label: str,
    policy: RegressionPolicy,
    comparable: list[AnalysisTrial],
) -> tuple[RegressionTrial, ...]:
    plan_report_to_dict(report)  # Validate mutable evidence, status and complete plan ordering.
    selection = Selection(policy.direction, policy.observation)
    intervals = IntervalPolicy(minimum_intervals=policy.minimum_intervals)
    trials = []
    for record in report.execution.trials:
        identifier = f"{label}:{record.spec.trial_id}"
        excluded = []
        if record.spec.phase == "warmup":
            excluded.append("warmup")
        if record.status != "completed":
            excluded.append(f"execution_{record.status}")
        if excluded:
            trials.append(
                RegressionTrial(identifier, record.spec.phase, record.status, tuple(excluded))
            )
            continue

        assert record.artifact is not None
        result = record.artifact.result
        comparable.append(AnalysisTrial(identifier, result))
        excluded.extend(_control_exclusions(record, result))
        summary = summary_throughput(
            result, direction=policy.direction, observation=policy.observation
        )
        stability = interval_stability(
            result,
            selection=selection,
            policy=intervals,
            threshold_bps=policy.threshold_bps,
            quantiles=(),
        )
        if summary.quality != "complete":
            excluded.append("summary_unavailable")
        if stability.quality != "complete":
            excluded.append("intervals_incomplete")
        elif summary.quality == "complete" and not _covers_summary(result, summary, stability):
            excluded.append("intervals_censored")
        trials.append(
            RegressionTrial(
                identifier, record.spec.phase, record.status, tuple(excluded), summary, stability
            )
        )
    return tuple(trials)


def _population(
    report: PlanExecutionReport, trials: tuple[RegressionTrial, ...], mixed: tuple[str, ...]
) -> tuple[RegressionPopulation, Fraction | None, Fraction | None]:
    """Never pool different methods or configurations even for descriptive statistics."""
    if mixed:
        trials = tuple(
            replace(row, exclusions=row.exclusions + mixed)
            if row.phase == "measured" and row.status == "completed"
            else row
            for row in trials
        )
    rates = []
    total = low = Fraction(0)
    for row, record in zip(trials, report.execution.trials, strict=True):
        if row.exclusions:
            continue
        summary, stability = row.throughput, row.stability
        assert summary and summary.bytes is not None and summary.measured_seconds is not None
        assert stability and stability.threshold_bps is not None and record.artifact
        # Carry exact ratios of the recorded decimal durations through the
        # inclusive decision. Rounding 13/30 and 10/30 before subtraction
        # would make a permitted 0.1 increase fail.
        rates.append(8 * summary.bytes / Fraction(str(summary.measured_seconds)))
        for interval in _selected_intervals(record.artifact.result, stability):
            assert interval.bytes is not None and interval.duration_seconds is not None
            duration = Fraction(str(interval.duration_seconds))
            total += duration
            if 8 * interval.bytes / interval.duration_seconds < stability.threshold_bps:
                low += duration
    median = statistics.median(rates) if rates else None
    fraction = low / total if total else None
    try:
        population = RegressionPopulation(
            trials,
            report.execution.execution_success,
            report.execution.stop_reason,
            len(rates),
            float(median) if median is not None else None,
            float(total),
            float(low),
            float(fraction) if fraction is not None else None,
        )
    except OverflowError as exc:
        raise ValueError("combined measurements exceed finite numeric range") from exc
    return population, median, fraction


def _differences(
    compatibility: CompatibilityAnalysis, trials: list[AnalysisTrial]
) -> tuple[SettingDifference, ...]:
    # Include observed native defaults even if neither plan requested them.
    # The report validator already checked the receipts of verified settings.
    fingerprints = {}
    for trial in trials:
        execution = trial.result.execution
        assert execution is not None
        observed = {
            name: list(setting.value) if isinstance(setting.value, list) else setting.value
            for name, setting in execution.configuration.effective.items()
            if setting.state == "verified" and name not in ("reverse", "bidirectional")
        }
        fingerprints[trial.trial_id] = observed | compatibility.fingerprints[trial.trial_id]
    if not fingerprints:
        return ()
    differences = []
    for name in sorted({name for fields in fingerprints.values() for name in fields}):
        values = {key: fields.get(name) for key, fields in fingerprints.items()}
        first = next(iter(values.values()))
        if any(value != first for value in values.values()):
            differences.append(
                SettingDifference(
                    name,
                    {k: v for k, v in values.items() if k.startswith("baseline:")},
                    {k: v for k, v in values.items() if k.startswith("candidate:")},
                )
            )
    return tuple(differences)


def compare_plan_reports(
    baseline: PlanExecutionReport,
    candidate: PlanExecutionReport,
    *,
    policy: RegressionPolicy,
    comparison: ComparisonPolicy,
) -> RegressionComparison:
    """Compare two validated, sequential v2 histories without rerunning traffic.

    Each median uses one endpoint summary per measured trial. Time below the
    threshold is pooled by measured duration across the same trials. A failure,
    censored history, missing measurement or mixed population withholds both
    decisions. Tolerances are inclusive. Input reports remain unchanged.
    """
    if not isinstance(baseline, PlanExecutionReport) or not isinstance(
        candidate, PlanExecutionReport
    ):
        raise ValueError("baseline and candidate must be sequential PlanExecutionReport instances")
    if not isinstance(policy, RegressionPolicy) or not isinstance(comparison, ComparisonPolicy):
        raise ValueError("explicit RegressionPolicy and ComparisonPolicy are required")
    policy = replace(policy)
    comparison = replace(comparison, allowed_differences=comparison.allowed_differences.copy())
    comparable: list[AnalysisTrial] = []
    baseline_trials = _measure(baseline, "baseline", policy, comparable)
    candidate_trials = _measure(candidate, "candidate", policy, comparable)
    compatibility = check_compatibility(comparable, policy=comparison)
    differences = _differences(compatibility, comparable)
    reasons = []
    mixed: dict[str, list[str]] = {"baseline": [], "candidate": []}
    for difference in differences:
        if difference.name in ("protocol", "method"):
            reasons.append(f"mixed_{difference.name}")
        elif difference.name not in next(iter(compatibility.fingerprints.values())):
            reasons.append(f"unmatched_setting:{difference.name}")
        for label, mapping in (
            ("baseline", difference.baseline),
            ("candidate", difference.candidate),
        ):
            values = iter(mapping.values())
            first = next(values, None)
            if any(v != first for v in values):
                mixed[label].append(f"mixed:{difference.name}")
    before, base, old_fraction = _population(baseline, baseline_trials, tuple(mixed["baseline"]))
    after, current, new_fraction = _population(
        candidate, candidate_trials, tuple(mixed["candidate"])
    )
    for label, population in (("baseline", before), ("candidate", after)):
        reasons.extend(f"{label}.{reason}" for reason in mixed[label])
        if not population.execution_success:
            reasons.append(f"{label}.execution_unsuccessful")
        if population.valid_trials < policy.minimum_valid_trials:
            reasons.append(f"{label}.insufficient_valid_trials")
        if any(row.exclusions and row.phase == "measured" for row in population.trials):
            reasons.append(f"{label}.excluded_measurements")
    if not compatibility.compatible:
        reasons.append("incompatible_or_unknown_settings")

    if base == 0:
        reasons.append("zero_baseline")
    if reasons:
        return RegressionComparison(
            policy, before, after, compatibility, differences, "inconclusive", tuple(reasons)
        )
    assert (
        base is not None
        and current is not None
        and old_fraction is not None
        and new_fraction is not None
    )
    relative = current / base - 1
    try:
        relative_change = float(relative)
    except OverflowError as exc:
        raise ValueError("relative throughput change exceeds finite numeric range") from exc
    increase = new_fraction - old_fraction
    slower = relative < -Fraction(str(policy.max_throughput_drop))
    less_stable = increase > Fraction(str(policy.max_below_threshold_increase))
    if slower:
        reasons.append("throughput_drop")
    if less_stable:
        reasons.append("more_time_below_threshold")
    return RegressionComparison(
        policy,
        before,
        after,
        compatibility,
        differences,
        "regression" if reasons else "no_regression",
        tuple(reasons),
        float(current - base),
        relative_change,
        float(increase),
        slower,
        less_stable,
    )


__all__ = [
    "RegressionComparison",
    "RegressionPolicy",
    "RegressionPopulation",
    "RegressionTrial",
    "SettingDifference",
    "compare_plan_reports",
]
