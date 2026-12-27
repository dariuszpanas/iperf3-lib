"""Offline recommendations from bounded, receipt-checked TCP sweeps."""

from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
from typing import Literal

from .analysis import AnalysisTrial, ComparisonPolicy, CompatibilityAnalysis, check_compatibility
from .result import Result
from .sweeps import (
    Direction,
    DirectionalSummary,
    Quality,
    SweepCell,
    SweepExclusion,
    SweepResult,
    SweepSample,
    _comparison_policy,
    _count,
    summarize_sweep,
)

type ResourcePreference = Literal["fewest_streams", "smallest_buffer"]


@dataclass(frozen=True)
class TcpTuningSample:
    """One measured receiver rate with client-side resource and sender evidence."""

    trial_id: str
    throughput_bps: float
    verified_parallel: int | None
    verified_socket_buffer_bytes: int | None
    send_buffer_bytes: int | None
    receive_buffer_bytes: int | None
    local_cpu_percent: float | None
    remote_cpu_percent: float | None
    retransmits: int | None
    eligible: bool
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class TcpTuningCell:
    """One tested parameter choice and all its measurements and exclusions."""

    cell_id: str
    parallel: int
    socket_buffer_bytes: int
    quality: Quality
    samples: tuple[TcpTuningSample, ...]
    exclusions: tuple[SweepExclusion, ...]
    median_throughput_bps: float | None


@dataclass(frozen=True)
class TcpTuningResult:
    """Qualified medians and the preference applied within a single direction."""

    direction: Direction
    preference: ResourcePreference
    best_fraction: float
    minimum_valid_trials: int
    cells: tuple[TcpTuningCell, ...]
    compatibility: CompatibilityAnalysis
    quality: Quality
    reasons: tuple[str, ...]
    best_median_bps: float | None
    qualifying_cell_ids: tuple[str, ...]
    recommended_cell_id: str | None


def _sample(sample: SweepSample, result: Result, direction: Direction) -> TcpTuningSample:
    observed = {check.name: check.observed for check in sample.setting_checks}
    reasons = []
    for check in sample.setting_checks:
        if check.state in ("unknown", "mismatch"):
            reason = check.state
            if result.execution is not None:
                setting = result.execution.configuration.effective.get(check.name)
                if setting is not None and setting.state == "unsupported":
                    reason = "unsupported"
            if check.name in ("sndbuf_actual", "rcvbuf_actual") and reason == "mismatch":
                reason = "below_request"
            reasons.append(f"{check.name}.{reason}")
    cpu = {item.locality: item.total_percent for item in result.cpu if item.endpoint != "unknown"}
    flow = next(flow for flow in result.flows if flow.direction == direction)

    def size(name: str) -> int | None:
        value = observed[name]
        return value if type(value) is int else None

    return TcpTuningSample(
        sample.trial_id,
        sample.throughput_bps,
        size("parallel"),
        size("socket_buffer_bytes"),
        size("sndbuf_actual"),
        size("rcvbuf_actual"),
        cpu.get("local"),
        cpu.get("remote"),
        flow.sender.retransmits if flow.sender else None,
        sample.eligible_for_cell,
        tuple(reasons),
    )


def _cell(
    planned: SweepCell, summary: DirectionalSummary, results: dict[str, Result]
) -> TcpTuningCell:
    requested = planned.config.socket_buffer_bytes
    assert requested is not None
    return TcpTuningCell(
        planned.cell_id,
        planned.config.parallel,
        requested,
        summary.quality,
        tuple(_sample(s, results[s.trial_id], summary.direction) for s in summary.samples),
        summary.exclusions,
        summary.median_throughput_bps if summary.quality != "insufficient_data" else None,
    )


def recommend_tcp_settings(
    sweep: SweepResult,
    *,
    comparison: ComparisonPolicy,
    direction: Direction = "client_to_server",
    best_fraction: float = 0.95,
    preference: ResourcePreference = "fewest_streams",
) -> TcpTuningResult:
    """Select a measured TCP cell within a fraction of the best eligible median.

    Require a randomized, traffic-budgeted socket buffer sweep, optionally
    crossed with parallelism. Recompute samples from the retained execution.
    Require at least two comparable cells with two or more eligible trials each.
    """
    if not isinstance(sweep, SweepResult):
        raise ValueError("sweep must be a SweepResult")
    if preference not in ("fewest_streams", "smallest_buffer"):
        raise ValueError("unknown TCP resource preference")
    if type(best_fraction) not in (float, int) or not 0 < best_fraction <= 1:
        raise ValueError("best_fraction must be in (0, 1]")
    if direction not in ("client_to_server", "server_to_client"):
        raise ValueError("unknown TCP direction")

    # Nested requests, evidence and summaries are mutable even in a frozen sweep.
    minimum = max(2, _count(sweep.minimum_valid_trials, "minimum_valid_trials", 1))
    validated = summarize_sweep(sweep.prepared, sweep.execution, minimum_valid_trials=minimum)
    names = {axis.name for axis in validated.prepared.axes}
    if "socket_buffer_bytes" not in names or names - {"parallel", "socket_buffer_bytes"}:
        raise ValueError("TCP tuning requires the socket_buffer_bytes axis and optional parallel")
    policy = _comparison_policy(validated.prepared, comparison)
    results = {
        record.spec.trial_id: record.artifact.result
        for record in validated.execution.trials
        if record.artifact is not None
    }
    cells = []
    for planned, summary in zip(validated.prepared.cells, validated.cells, strict=True):
        selected = next((item for item in summary.directions if item.direction == direction), None)
        if selected is None:
            raise ValueError("direction unavailable in this sweep method")
        cells.append(_cell(planned, selected, results))

    # Under-sampled cells stay visible but cannot set the reference rate or
    # introduce a different environment into the comparison population.
    eligible = [cell for cell in cells if cell.median_throughput_bps is not None]
    compatibility = check_compatibility(
        [
            AnalysisTrial(sample.trial_id, results[sample.trial_id])
            for cell in eligible
            for sample in cell.samples
            if sample.eligible
        ],
        policy=policy,
    )
    reasons = []
    if validated.prepared.order != "randomized":
        reasons.append("randomized_order_required")
    if validated.prepared.plan.budget.max_payload_bytes is None:
        reasons.append("payload_budget_required")
    if len(eligible) < 2:
        reasons.append("fewer_than_two_qualified_cells")
    if not compatibility.compatible:
        reasons.append("incompatible_or_unknown_evidence")
    best = None
    qualifying: list[TcpTuningCell] = []
    if not reasons:
        best = max(c.median_throughput_bps for c in eligible if c.median_throughput_bps is not None)
        if best == 0:
            reasons.append("zero_reference")
        else:
            # Include equality at decimal boundaries such as 55% of 800 bps.
            threshold = Fraction(str(best_fraction)) * Fraction(str(best))
            qualifying = [
                c
                for c in eligible
                if c.median_throughput_bps is not None
                and Fraction(str(c.median_throughput_bps)) >= threshold
            ]

    def resources(cell: TcpTuningCell) -> tuple[int, int]:
        if preference == "fewest_streams":
            return cell.parallel, cell.socket_buffer_bytes
        return cell.socket_buffer_bytes, cell.parallel

    qualifying.sort(key=resources)
    quality: Quality = (
        "insufficient_data"
        if not qualifying
        else "partial"
        if compatibility.quality == "partial" or any(c.quality != "complete" for c in cells)
        else "complete"
    )
    return TcpTuningResult(
        direction,
        preference,
        best_fraction,
        validated.minimum_valid_trials,
        tuple(cells),
        compatibility,
        quality,
        tuple(reasons),
        best,
        tuple(c.cell_id for c in qualifying),
        qualifying[0].cell_id if qualifying else None,
    )


__all__ = [
    "ResourcePreference",
    "TcpTuningCell",
    "TcpTuningResult",
    "TcpTuningSample",
    "recommend_tcp_settings",
]
