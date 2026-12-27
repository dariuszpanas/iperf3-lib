"""Bounded TCP tuning against a real listener, including saved measurement replay."""

from statistics import median

import pytest

from iperf3_lib.analysis import ComparisonPolicy
from iperf3_lib.config import ClientConfig
from iperf3_lib.intent import RateIntent
from iperf3_lib.sweep_reports import dumps_sweep_report, loads_sweep_report, report_from_sweep
from iperf3_lib.sweeps import SweepAxis, prepare_sweep, run_sweep
from iperf3_lib.trials import PlanBudget, TrialPolicy

pytestmark = pytest.mark.integration


def _bounded_client(spec):
    from iperf3_lib.iperf_client import Client

    return Client(spec.config, rate_intent=spec.rate_intent).run(timeout=15)


def _check_native_sample(sample, record):
    config = record.spec.resolved_config
    result = record.artifact.result
    start, end = result.raw["start"], result.raw["end"]
    receipts = result.extensions["iperf3_lib.native_configuration"]
    effective = result.execution.configuration.effective
    for name, getter in (
        ("parallel", "iperf_get_test_num_streams"),
        ("socket_buffer_bytes", "iperf_get_test_socket_bufsize"),
    ):
        expected = getattr(config, name)
        assert receipts[name]["getter"] == getter
        assert receipts[name]["value"] == expected
        assert effective[name].state == "verified"
        assert effective[name].value == expected
    assert start["test_start"]["num_streams"] == config.parallel
    assert sample.verified_parallel == config.parallel
    assert start["test_start"]["target_bitrate"] == 1_000_000 // config.parallel
    assert (
        sample.verified_socket_buffer_bytes == start["sock_bufsize"] == config.socket_buffer_bytes
    )
    # Kernel readbacks can differ from the requested size and from each other.
    assert sample.send_buffer_bytes == start["sndbuf_actual"] >= config.socket_buffer_bytes
    assert sample.receive_buffer_bytes == start["rcvbuf_actual"] >= config.socket_buffer_bytes
    cpu = next(item for item in result.cpu if item.locality == "local")
    assert cpu.endpoint == "client"
    assert (
        sample.local_cpu_percent
        == cpu.total_percent
        == end["cpu_utilization_percent"]["host_total"]
    )
    assert (
        sample.retransmits == result.flows[0].sender.retransmits == end["sum_sent"]["retransmits"]
    )
    assert sample.eligible
    received = end["sum_received"]
    assert received["bytes"] > 0 and received["seconds"] > 0
    return 8 * received["bytes"] / received["seconds"]


def test_native_tcp_tuning_uses_reloaded_measurements(iperf3_server, tmp_path):
    """Verify each recommendation against actual buffers, counters and repeated receiver rates."""
    from iperf3_lib.tcp_tuning import recommend_tcp_settings

    host, port = iperf3_server
    plan = prepare_sweep(
        ClientConfig(host, port=port, duration=1, blksize=4096),
        (SweepAxis("parallel", (1, 2)), SweepAxis("socket_buffer_bytes", (8192, 16384))),
        rate_intent=RateIntent(aggregate_bps_per_direction=1_000_000),
        policy=TrialPolicy(repetitions=2, max_trials=8, stop_on_error=True),
        budget=PlanBudget(max_active_seconds=8, max_payload_bytes=1_000_000),
        order="randomized",
        seed=31,
    )
    policy = ComparisonPolicy("tcp-tuning", ("client", "server"))
    sweep = run_sweep(
        plan, executor=_bounded_client, minimum_valid_trials=2, comparison_policy=policy
    )
    assert sweep.execution.execution_success, sweep.execution
    report = report_from_sweep(sweep)
    path = tmp_path / "tcp-sweep.json"
    path.write_text(dumps_sweep_report(report), encoding="utf-8")
    saved = loads_sweep_report(path.read_bytes())
    assert saved.schema_version == 2
    assert saved.result == sweep

    tuning = recommend_tcp_settings(saved.result, comparison=policy, best_fraction=0.95)
    records = {record.spec.trial_id: record for record in saved.result.execution.trials}
    assert len(records) == 8
    cells = {cell.cell_id: cell for cell in tuning.cells}
    assert len(cells) == len(tuning.cells) == 4
    medians = {}
    for planned in plan.cells:
        cell = cells[planned.cell_id]
        assert cell.parallel == planned.config.parallel
        assert cell.socket_buffer_bytes == planned.config.socket_buffer_bytes
        assert sorted(sample.trial_id for sample in cell.samples) == sorted(planned.trial_ids)
        rates = [_check_native_sample(sample, records[sample.trial_id]) for sample in cell.samples]
        medians[cell.cell_id] = median(rates)
        assert cell.median_throughput_bps == pytest.approx(medians[cell.cell_id])

    threshold = 0.95 * max(medians.values())
    qualifying = {key for key, value in medians.items() if value >= threshold}
    assert set(tuning.qualifying_cell_ids) == qualifying
    assert tuning.recommended_cell_id in qualifying
    assert cells[tuning.recommended_cell_id].parallel == min(
        cells[key].parallel for key in qualifying
    )
