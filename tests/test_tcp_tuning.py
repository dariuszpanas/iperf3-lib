"""Reproducible TCP resource comparisons with deterministic native-shaped observations."""

from dataclasses import replace

import pytest
from sweep_helpers import measured, prepared

from iperf3_lib.analysis import ComparisonPolicy
from iperf3_lib.config import ClientConfig
from iperf3_lib.exceptions import UnsupportedFeatureError
from iperf3_lib.intent import RateIntent
from iperf3_lib.reports import ReportValidationError
from iperf3_lib.result import VerifiedSetting, result_from_iperf_json
from iperf3_lib.sweep_reports import (
    BUFFER_SWEEP_ALGORITHM,
    SWEEP_ALGORITHM,
    dumps_sweep_report,
    loads_sweep_report,
    report_from_sweep,
    sweep_report_from_dict,
    sweep_report_to_dict,
)
from iperf3_lib.sweeps import SweepAxis, run_sweep
from iperf3_lib.tcp_tuning import recommend_tcp_settings
from iperf3_lib.trials import PlanBudget, TrialPolicy

_BUFFERS = SweepAxis("socket_buffer_bytes", (8192, 16384))
_AXES = (SweepAxis("parallel", (1, 2)), _BUFFERS)
_COUNTS = {(1, 8192): 90, (1, 16384): 95, (2, 8192): 100, (2, 16384): 97}
_POLICY = ComparisonPolicy("tcp", ("client", "server"))
_GETTERS = "iperf3_lib.native_configuration"


def _observed(spec, *, count=None):
    cfg = spec.resolved_config
    size = cfg.socket_buffer_bytes
    if count is None:
        count = _COUNTS[cfg.parallel, size]
    source = measured(spec, count=count)
    raw = source.raw
    raw["start"].update(sock_bufsize=size, sndbuf_actual=2 * size, rcvbuf_actual=size)
    raw["end"]["cpu_utilization_percent"] = {"host_total": 0.0, "remote_total": 12.5}
    raw["end"]["sum_sent"]["retransmits"] = 0
    if cfg.bidirectional:
        raw["end"]["sum_sent_bidir_reverse"]["retransmits"] = 3
        raw["end"]["sum_received_bidir_reverse"]["bytes"] = 2 * count
    result = result_from_iperf_json(raw)
    result.extensions.update(source.extensions)
    result.extensions[_GETTERS] = {
        "socket_buffer_bytes": {"getter": "iperf_get_test_socket_bufsize", "value": size},
        "parallel": {"getter": "iperf_get_test_num_streams", "value": cfg.parallel},
    }
    result.execution.configuration.effective["socket_buffer_bytes"] = VerifiedSetting(
        size, "verified", [f"/extensions/{_GETTERS}/socket_buffer_bytes/value"]
    )
    return result


def _sweep(executor=_observed, *, axes=_AXES, order="randomized", minimum=2, **kwargs):
    plan = prepared(axes=axes, order=order, seed=42 if order == "randomized" else None, **kwargs)
    return run_sweep(plan, executor=executor, minimum_valid_trials=minimum)


def _recommend(sweep, **kwargs):
    return recommend_tcp_settings(sweep, comparison=_POLICY, **kwargs)


def test_threshold_preference_and_client_receipts_survive_archive():
    """Aggregate traffic stays fixed across randomized stream counts and OS readbacks."""
    sweep = _sweep(
        base=ClientConfig("127.0.0.1", duration=1),
        rate_intent=RateIntent(aggregate_bps_per_direction=1_000_000),
        policy=TrialPolicy(repetitions=2, warmup_runs=1),
    )
    saved = loads_sweep_report(dumps_sweep_report(report_from_sweep(sweep)))
    assert (saved.schema_version, saved.algorithm_revision) == (2, BUFFER_SWEEP_ALGORITHM)
    outcome = _recommend(saved.result)
    assert outcome.quality == "complete"
    assert outcome.best_median_bps == 800
    assert outcome.qualifying_cell_ids == ("cell-0001", "cell-0002", "cell-0003")
    assert outcome.recommended_cell_id == "cell-0001"
    assert _recommend(sweep, preference="smallest_buffer").recommended_cell_id == "cell-0002"
    assert _recommend(sweep, best_fraction=1).qualifying_cell_ids == ("cell-0002",)
    for cell in outcome.cells:
        assert [e.reason for e in cell.exclusions] == ["warmup_run"]
        assert len(cell.samples) == 2
        for sample in cell.samples:
            assert sample.eligible and sample.reasons == ()
            assert sample.verified_parallel == cell.parallel
            assert sample.verified_socket_buffer_bytes == cell.socket_buffer_bytes
            assert sample.send_buffer_bytes == cell.socket_buffer_bytes * 2
            assert sample.receive_buffer_bytes == cell.socket_buffer_bytes
            assert sample.local_cpu_percent == sample.retransmits == 0
            assert sample.remote_cpu_percent == 12.5


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("sndbuf_actual", 100, "sndbuf_actual.below_request"),
        ("rcvbuf_actual", None, "rcvbuf_actual.unknown"),
        ("sndbuf_actual", True, "sndbuf_actual.unknown"),
        ("sndbuf_actual", 2**40, "sndbuf_actual.unknown"),
        ("sock_bufsize", 0, "sock_bufsize.mismatch"),
        ("parallel", 9, "parallel_getter.mismatch"),
        ("socket_buffer_bytes", 9000, "socket_buffer_getter.mismatch"),
        ("getter", "unrelated", "socket_buffer_getter.unknown"),
        ("unsupported", None, "socket_buffer_bytes.unsupported"),
    ],
)
def test_capped_and_unverified_fastest_cell_is_visible_but_cannot_set_reference(
    field, value, reason
):
    """A high observed receiver rate cannot override the receipt checks."""

    def observed(spec):
        result = _observed(spec)
        if spec.cell_id == "cell-0002":
            if field in ("socket_buffer_bytes", "parallel"):
                result.extensions[_GETTERS][field]["value"] = value
            elif field == "getter":
                result.extensions[_GETTERS]["socket_buffer_bytes"]["getter"] = value
            elif field == "unsupported":
                result.execution.configuration.effective["socket_buffer_bytes"] = VerifiedSetting(
                    None, "unsupported", ["/raw/start/version"]
                )
            else:
                result.raw["start"][field] = value
        return result

    outcome = _recommend(_sweep(observed))
    assert outcome.quality == "partial"
    assert outcome.best_median_bps == 97 * 8
    blocked = next(c for c in outcome.cells if c.cell_id == "cell-0002")
    assert blocked.median_throughput_bps is None
    assert blocked.cell_id not in outcome.qualifying_cell_ids
    assert all(
        reason in s.reasons and not s.eligible and s.throughput_bps == 800 for s in blocked.samples
    )


def test_exact_fraction_of_best_includes_boundary_and_breaks_resource_ties():
    """Keep exact decimal thresholds inclusive regardless of cell order."""

    def observed(spec):
        return _observed(spec, count=55 if spec.config.parallel == 1 else 100)

    sweep = _sweep(observed)
    outcome = _recommend(sweep, best_fraction=0.55)
    assert len(outcome.qualifying_cell_ids) == 4
    assert outcome.recommended_cell_id == "cell-0000"
    assert _recommend(sweep, best_fraction=0.55001).recommended_cell_id == "cell-0002"


@pytest.mark.parametrize(
    ("marker", "value", "reason"),
    [
        ("accepted_connection", {}, "client_evidence_required"),
        ("protocol", "UDP", "protocol_mismatch"),
        ("reverse", 1, "method_mismatch"),
    ],
)
def test_conflicting_raw_role_and_method_are_excluded(marker, value, reason):
    """Do not attach client-side readbacks to contradictory native identities."""

    def observed(spec):
        result = _observed(spec)
        start = result.raw["start"]
        target = start if marker == "accepted_connection" else start["test_start"]
        target[marker] = value
        return result

    outcome = _recommend(_sweep(observed))
    assert outcome.recommended_cell_id is None
    assert {e.reason for c in outcome.cells for e in c.exclusions} == {reason}


def test_failed_unsupported_and_insufficient_cells_are_retained():
    """Even a partially failed experiment retains every attempted configuration."""

    def execute(spec):
        if spec.cell_id == "cell-0000":
            raise UnsupportedFeatureError("getter unavailable")
        if spec.cell_id == "cell-0001":
            return measured(spec, failed=True)
        return _observed(spec)

    outcome = _recommend(_sweep(execute))
    assert outcome.quality == "partial"
    assert {e.reason for c in outcome.cells for e in c.exclusions} == {"unsupported", "failed"}
    assert len(outcome.cells) == 4
    assert outcome.recommended_cell_id == "cell-0002"
    insufficient = _recommend(_sweep(minimum=3))
    assert insufficient.quality == "insufficient_data"
    assert "fewer_than_two_qualified_cells" in insufficient.reasons
    assert insufficient.recommended_cell_id is None
    assert all(len(c.samples) == 2 for c in insufficient.cells)


@pytest.mark.parametrize(
    ("kwargs", "reason"),
    [
        ({"policy": TrialPolicy(repetitions=1), "minimum": 1}, "fewer_than_two_qualified_cells"),
        ({"order": "declared"}, "randomized_order_required"),
        ({"budget": PlanBudget(100, None)}, "payload_budget_required"),
        ({"axes": (SweepAxis("socket_buffer_bytes", (8192,)),)}, "fewer_than_two_qualified_cells"),
    ],
)
def test_weak_experiments_withhold_a_recommendation(kwargs, reason):
    """A descriptive sweep alone need not be a bounded repeated comparison."""
    outcome = _recommend(_sweep(**kwargs))
    assert outcome.recommended_cell_id is None
    assert reason in outcome.reasons


def test_zero_and_incompatible_populations_and_untrusted_summaries():
    """Check actual trials again before selecting a configuration offline."""

    def mixed(spec):
        result = _observed(spec)
        if spec.config.parallel == 2:
            result.execution.native_version = "iperf 3.19.1"
        return result

    zero = _recommend(_sweep(lambda spec: _observed(spec, count=0)))
    assert zero.reasons == ("zero_reference",)
    assert zero.recommended_cell_id is None
    assert _recommend(_sweep(mixed)).reasons == ("incompatible_or_unknown_evidence",)
    normal = _sweep()
    assert _recommend(replace(normal, cells=())) == _recommend(normal)


def test_bidirectional_rates_and_retransmits_are_independent():
    """Follow the selected receiver and the corresponding sender only."""
    sweep = _sweep(base=ClientConfig("127.0.0.1", duration=1, rate=1000000, bidirectional=True))
    forward = _recommend(sweep)
    reverse = _recommend(sweep, direction="server_to_client")
    assert reverse.best_median_bps == 2 * forward.best_median_bps
    assert {s.retransmits for c in reverse.cells for s in c.samples} == {3}


def test_sweep_schema_is_bound_to_the_axis_and_rejects_changed_measurements():
    """Fixed controls still write v1, and a buffer comparison cannot masquerade as v1."""
    prior = run_sweep(
        prepared(
            base=ClientConfig("127.0.0.1", duration=1, rate=1000000, socket_buffer_bytes=8192)
        ),
        executor=_observed,
    )
    old = report_from_sweep(prior)
    assert (old.schema_version, old.algorithm_revision) == (1, SWEEP_ALGORITHM)
    assert loads_sweep_report(dumps_sweep_report(old)) == old
    with pytest.raises(ValueError, match="socket_buffer_bytes"):
        _recommend(prior)
    mapping = sweep_report_to_dict(report_from_sweep(_sweep()))
    with pytest.raises(ReportValidationError, match="version 2"):
        sweep_report_from_dict(dict(mapping, schema_version=1, algorithm_revision=SWEEP_ALGORITHM))
    mapping["result"]["cells"][0]["directions"][0]["samples"][0]["setting_checks"] = []
    with pytest.raises(ReportValidationError, match="frozen v2"):
        sweep_report_from_dict(mapping)
    with pytest.raises(ReportValidationError):
        report_from_sweep(None)


def test_invalid_admission_and_selection():
    """Reject unknown axes, non-TCP combinations and untested directions."""
    for bad in (True, None, -1, 0, 0.5):
        with pytest.raises(ValueError):
            SweepAxis("socket_buffer_bytes", (bad,))
    with pytest.raises(ValueError, match="TCP"):
        prepared(axes=(_BUFFERS, SweepAxis("protocol", ("tcp", "udp"))))
    with pytest.raises(ValueError, match="socket_buffer_bytes"):
        prepared(axes=(SweepAxis("socket_buffer_bytes", (2**30,)),))
    sweep = _sweep(axes=(_BUFFERS,))
    assert _recommend(sweep).recommended_cell_id == "cell-0001"
    for value in (0, -1, 2, True, float("nan"), float("inf")):
        with pytest.raises(ValueError, match="best_fraction"):
            _recommend(sweep, best_fraction=value)
    with pytest.raises(ValueError, match="preference"):
        _recommend(sweep, preference="largest")
    with pytest.raises(ValueError, match="direction"):
        _recommend(sweep, direction="server_to_client")
