"""Offline evidence and identity rules for paired TCP diagnostics."""

import json
from pathlib import Path

import pytest

from iperf3_lib.analysis import EvidenceRef
from iperf3_lib.artifacts import artifact_from_result, dumps_artifact, loads_artifact
from iperf3_lib.result import result_from_iperf_json
from iperf3_lib.tcp_diagnostics import paired_tcp_diagnostics

_FIXTURES = Path(__file__).parent / "fixtures" / "native"


def _raw(role, case="tcp-reverse", version="3.22"):
    return json.loads((_FIXTURES / version / f"{case}-{role}.json").read_bytes())


def _archive(raw):
    return artifact_from_result(result_from_iperf_json(raw))


@pytest.mark.parametrize("version", ["3.19.1", "3.21", "3.22"])
@pytest.mark.parametrize("method", ["forward", "reverse", "bidirectional", "warmup"])
def test_pair_uses_local_evidence_across_versions_and_directions(method, version):
    """Keep each reporter's timeline, socket IDs, measured zeros, and canonical indexes."""
    client_raw = _raw("client", f"tcp-{method}", version)
    server_raw = _raw("server", f"tcp-{method}", version)
    server = _archive(server_raw)
    client_raw["server_output_json"] = server_raw
    client = loads_artifact(dumps_artifact(_archive(client_raw)))
    embedded = paired_tcp_diagnostics(client)
    explicit = paired_tcp_diagnostics(client, server=server)
    assert embedded.server_source == "embedded"
    assert explicit.server_source == "artifact"
    assert embedded.directions == explicit.directions
    assert embedded.cpu == explicit.cpu
    assert not embedded.diagnostics
    assert embedded.method == ("forward" if method == "warmup" else method)
    assert [cpu.endpoint for cpu in embedded.cpu] == ["client", "server"]
    assert all(cpu.locality == "local" for cpu in embedded.cpu)
    assert len(embedded.directions) == (2 if method == "bidirectional" else 1)
    for row in embedded.directions:
        forward = row.direction == "client_to_server"
        sender, receiver = (
            (client.result, server.result) if forward else (server.result, client.result)
        )
        assert row.sender_endpoint == sender.reporting_role
        assert row.receiver_reporter == receiver.reporting_role
        index = next(i for i, f in enumerate(receiver.flows) if f.direction == row.direction)
        measured = receiver.flows[index].receiver
        assert (
            row.receiver_throughput.throughput_bps == 8 * measured.bytes / measured.duration_seconds
        )
        assert row.receiver_throughput.evidence[0] == EvidenceRef(
            f"/flows/{index}/receiver/bytes", receiver.reporting_role
        )
        assert row.sender_intervals
        for sample in row.sender_intervals:
            origin = sender.intervals[int(sample.evidence.path.split("/")[-1])]
            assert sample.evidence.trial_id == sender.reporting_role
            assert sample.stream_id == origin.stream_id
            assert sample.start_seconds == origin.start_seconds
            assert sample.end_seconds == origin.end_seconds
            assert sample.omitted == origin.omitted
            assert sample.smoothed_rtt_seconds == origin.tcp.smoothed_rtt_seconds
            assert sample.send_congestion_window_bytes == origin.tcp.send_congestion_window_bytes
            assert sample.retransmits == origin.retransmits
        assert any(sample.omitted for sample in row.sender_intervals) == (method == "warmup")
    assert any(
        sample.retransmits == 0 for row in embedded.directions for sample in row.sender_intervals
    )


@pytest.mark.parametrize("case", ["tcp-forward", "tcp-reverse", "tcp-bidirectional"])
@pytest.mark.parametrize("text", [True, False])
def test_unpaired_client_keeps_its_own_observations(case, text):
    """A remote receiver summary is identified as client-reported when server JSON is absent."""
    raw = _raw("client", case)
    if text:
        raw["server_output_text"] = "not JSON"
    report = paired_tcp_diagnostics(_archive(raw))
    assert report.server_source == "unavailable"
    assert report.diagnostics[0].code == ("server.text" if text else "server.missing")
    assert [cpu.endpoint for cpu in report.cpu] == ["client"]
    for flow in report.directions:
        assert flow.receiver_reporter == "client"
        assert flow.receiver_throughput.bytes > 0
        if flow.direction == "server_to_client":
            assert not flow.sender_intervals
            assert any(d.code == "sender.missing" for d in report.diagnostics)
        else:
            assert flow.sender_intervals


@pytest.mark.parametrize(
    "change",
    [
        lambda data: data.pop("end"),
        lambda data: data["start"]["test_start"].pop("protocol"),
        lambda data: data["start"]["test_start"].pop("reverse"),
        lambda data: data["intervals"][0]["streams"][0].update(end=-1),
        lambda data: data["end"]["streams"].append(data["end"]["streams"][0]),
        lambda data: data.update(intervals=23),
    ],
)
def test_incomplete_embedded_data_preserves_client_evidence(change):
    """Embedded data must pass artifact-level validation before use."""
    server = _raw("server")
    change(server)
    client = _archive(dict(_raw("client"), server_output_json=server))
    report = paired_tcp_diagnostics(client)
    assert report.server_source == "unavailable"
    assert report.diagnostics[0].code == "server.unusable"
    assert report.directions[0].receiver_throughput.bytes > 0
    assert not report.directions[0].sender_intervals


@pytest.mark.parametrize("embedded", [True, False])
def test_unrelated_pairs_raise_without_exposing_the_cookie(embedded):
    """A conflicting run identity must never attribute measurements to another run."""
    other = _raw("server")
    other["start"]["cookie"] = "different-run"
    client = _archive(dict(_raw("client"), server_output_json=other))
    with pytest.raises(ValueError, match="cookies differ") as caught:
        paired_tcp_diagnostics(client, server=None if embedded else _archive(other))
    assert "different-run" not in str(caught.value)
    assert (
        paired_tcp_diagnostics(client, server=_archive(_raw("server"))).server_source == "artifact"
    )


@pytest.mark.parametrize("value", [None, "  ", 123])
def test_absent_cookie_cannot_establish_identity(value):
    """Allow a partial client report, but reject an explicit unverifiable pair."""
    server = _raw("server")
    server["start"]["cookie"] = value
    client = _archive(dict(_raw("client"), server_output_json=server))
    report = paired_tcp_diagnostics(client)
    assert report.server_source == "unavailable"
    assert report.diagnostics[0].code == "server.unverified"
    with pytest.raises(ValueError, match="cookie"):
        paired_tcp_diagnostics(client, server=_archive(server))


def test_endpoint_and_method_conflicts():
    """Pairing requires two completed TCP endpoints performing the same method."""
    client = _archive(_raw("client"))
    with pytest.raises(ValueError, match="reporting role"):
        paired_tcp_diagnostics(client, server=client)
    with pytest.raises(ValueError, match="TCP"):
        paired_tcp_diagnostics(_archive(_raw("client", "udp")))
    with pytest.raises(ValueError, match="completed"):
        paired_tcp_diagnostics(_archive(dict(_raw("client"), error="failed")))
    with pytest.raises(ValueError, match="methods differ"):
        paired_tcp_diagnostics(client, server=_archive(_raw("server", "tcp-forward")))
    with pytest.raises(ValueError, match="method must be known"):
        unknown = _raw("client")
        del unknown["start"]["test_start"]["reverse"]
        paired_tcp_diagnostics(_archive(unknown))


@pytest.mark.parametrize(
    "change",
    [
        lambda start: start.update(connecting_to={}),
        lambda start: start["test_start"].update(protocol="UDP"),
        lambda start: start["test_start"].update(reverse=0),
        lambda start: start["test_start"].update(bidir=1),
    ],
)
def test_reject_mutated_native_identity(change):
    """Contradictory raw identity receipts cannot override the canonical method."""
    server = _archive(_raw("server"))
    change(server.result.raw["start"])
    with pytest.raises(ValueError, match="contradicts"):
        paired_tcp_diagnostics(_archive(_raw("client")), server=server)


def test_unqualified_producer_and_missing_receiver_summary_are_visible():
    """Explicit missing measurements retain endpoint attribution instead of becoming zero."""
    server = _raw("server", "tcp-forward")
    del server["end"]["sum_received"]
    client = _raw("client", "tcp-forward")
    del client["start"]["version"]
    client["server_output_json"] = server
    report = paired_tcp_diagnostics(_archive(client))
    assert report.server_source == "embedded"
    assert {"sender.partial", "cpu.unavailable"} <= {d.code for d in report.diagnostics}
    flow = report.directions[0]
    assert all(row.smoothed_rtt_seconds is None for row in flow.sender_intervals)
    assert flow.receiver_throughput.throughput_bps is None
    assert flow.receiver_throughput.diagnostics[0].evidence[0].trial_id == "server"


def test_diagnostics_detach_and_leave_artifacts_unchanged():
    """Nested CPU evidence cannot alias the input artifacts."""
    client, server = _archive(_raw("client")), _archive(_raw("server"))
    before = (dumps_artifact(client), dumps_artifact(server))
    report = paired_tcp_diagnostics(client, server=server)
    report.cpu[0].evidence_paths.clear()
    assert before == (dumps_artifact(client), dumps_artifact(server))
    server.result.cpu[0].evidence_paths.clear()
    assert report.cpu[1].evidence_paths
    with pytest.raises(ValueError, match="evidence"):
        paired_tcp_diagnostics(client, server=server)


@pytest.mark.parametrize(
    "name,conflict", [("protocol", "udp"), ("reverse", False), ("bidirectional", True)]
)
def test_verified_settings_must_agree_with_identity(name, conflict):
    """A contradictory verified setting can survive a schema-v1 archive round trip."""
    server = _archive(_raw("server"))
    server.result.execution.configuration.effective[name].value = conflict
    with pytest.raises(ValueError, match=f"verified {name}"):
        paired_tcp_diagnostics(
            _archive(_raw("client")), server=loads_artifact(dumps_artifact(server))
        )


def test_missing_sender_stream_is_partial_without_losing_known_samples():
    """Report a mismatch with verified parallelism and retain the remaining stream."""
    server = _raw("server")
    for interval in server["intervals"]:
        interval["streams"] = interval["streams"][:1]
    report = paired_tcp_diagnostics(_archive(dict(_raw("client"), server_output_json=server)))
    assert report.server_source == "embedded"
    assert "sender.partial" in {d.code for d in report.diagnostics}
    assert len(report.directions[0].sender_intervals) == 1


def test_invalid_derived_rate_falls_back_only_for_embedded_receiver():
    """An unusably short measured duration must not erase the client observation."""
    server = _raw("server", "tcp-forward")
    server["end"]["sum_received"]["seconds"] = 5e-324
    client = _archive(dict(_raw("client", "tcp-forward"), server_output_json=server))
    report = paired_tcp_diagnostics(client)
    assert "receiver.unusable" in {d.code for d in report.diagnostics}
    assert report.directions[0].receiver_reporter == "client"
    assert report.directions[0].receiver_throughput.bytes > 0
    with pytest.raises(ValueError, match="throughput"):
        paired_tcp_diagnostics(client, server=_archive(server))
