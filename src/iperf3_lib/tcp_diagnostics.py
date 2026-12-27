"""Offline TCP diagnostics from independently recorded endpoint observations."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Literal

from .analysis import (
    AnalysisDiagnostic,
    Direction,
    EvidenceRef,
    ThroughputAnalysis,
    summary_throughput,
)
from .artifacts import ResultArtifact, artifact_from_result, artifact_to_dict
from .result import EndpointCpuEvidence, ReportingRole, Result, result_from_iperf_json

type _Source = Literal["artifact", "embedded", "unavailable"]
type _Method = Literal["forward", "reverse", "bidirectional"]


@dataclass(frozen=True)
class TcpSenderInterval:
    """One sender-local stream interval, retaining its clock and omission flag."""

    stream_id: int | None
    start_seconds: float | None
    end_seconds: float | None
    omitted: bool | None
    smoothed_rtt_seconds: float | None
    send_congestion_window_bytes: int | None
    retransmits: int | None
    evidence: EvidenceRef


@dataclass(frozen=True)
class TcpDirectionDiagnostics:
    """One traffic direction with independently sourced sender and receiver data."""

    direction: Direction
    sender_endpoint: ReportingRole
    sender_intervals: tuple[TcpSenderInterval, ...]
    receiver_reporter: ReportingRole
    receiver_throughput: ThroughputAnalysis


@dataclass(frozen=True)
class PairedTcpDiagnostics:
    """A detached endpoint comparison, including limitations of the available evidence."""

    method: _Method
    server_source: _Source
    directions: tuple[TcpDirectionDiagnostics, ...]
    cpu: tuple[EndpointCpuEvidence, ...]
    diagnostics: tuple[AnalysisDiagnostic, ...]


def _identity(result: Result, role: ReportingRole) -> tuple[_Method, str | None]:
    if result.reporting_role != role:
        raise ValueError(f"expected a {role} reporting role")
    if result.protocol != "tcp":
        raise ValueError("paired diagnostics require TCP")
    execution = result.execution
    if execution is None or execution.status != "completed" or not result.ok:
        raise ValueError(f"expected a completed {role} run")
    method = execution.method
    if method == "unknown":
        raise ValueError("TCP execution method must be known")
    for name, expected_value in (
        ("protocol", "tcp"),
        ("reverse", method == "reverse"),
        ("bidirectional", method == "bidirectional"),
    ):
        setting = execution.configuration.effective.get(name)
        if setting and setting.state == "verified" and setting.value != expected_value:
            raise ValueError(f"verified {name} contradicts the {role} execution")

    start = result.raw.get("start", {})
    if not isinstance(start, dict):
        raise ValueError("invalid native start metadata")
    opposite = "accepted_connection" if role == "client" else "connecting_to"
    if opposite in start:
        raise ValueError(f"native start contradicts the {role} reporting role")
    # The v1 artifact validator checks canonical fields independently of raw
    # JSON. Reject contradictory identity receipts before attributing samples.
    test = start.get("test_start", {})
    if not isinstance(test, dict):
        raise ValueError("invalid native test_start metadata")
    if "protocol" in test and str(test["protocol"]).lower() != "tcp":
        raise ValueError("native protocol contradicts TCP")
    for field in ("reverse", "bidir", "bidirectional"):
        if field in test:
            flag = test[field]
            expected = method == ("reverse" if field == "reverse" else "bidirectional")
            if type(flag) not in (bool, int) or flag != expected:
                raise ValueError(f"native {field} contradicts execution method")
    cookie = start.get("cookie")
    return method, cookie if isinstance(cookie, str) and cookie.strip() else None


def _server_result(
    client: Result,
    server: ResultArtifact | None,
    diagnostics: list[AnalysisDiagnostic],
) -> tuple[Result | None, _Source]:
    if server is not None:
        artifact_to_dict(server)
        return server.result, "artifact"

    embedded = client.raw.get("server_output_json")
    if embedded is None:
        text = "server_output_text" in client.raw
        diagnostics.append(
            AnalysisDiagnostic(
                "server.text" if text else "server.missing",
                "Server output is text only." if text else "No server JSON was recorded.",
                (EvidenceRef("/raw/server_output_text" if text else "/raw", "client"),),
            )
        )
        return None, "unavailable"

    try:
        remote = result_from_iperf_json(embedded, reporting_role="server")
        # Apply the same canonical invariants as a separately supplied artifact.
        # Native normalization alone accepts partial measurements.
        remote = artifact_from_result(remote).result
    except (ValueError, TypeError, OverflowError):
        remote = None
    if (
        remote is None
        or not remote.ok
        or remote.protocol is None
        or remote.execution is None
        or remote.execution.method == "unknown"
    ):
        diagnostics.append(
            AnalysisDiagnostic(
                "server.unusable",
                "Embedded server JSON is malformed or incomplete.",
                (EvidenceRef("/raw/server_output_json", "client"),),
            )
        )
        return None, "unavailable"
    return remote, "embedded"


def _throughput(
    receiver: Result, direction: Direction, reporter: ReportingRole
) -> ThroughputAnalysis:
    measured = summary_throughput(receiver, direction=direction, observation="receiver")

    def scoped(refs: tuple[EvidenceRef, ...]) -> tuple[EvidenceRef, ...]:
        return tuple(replace(ref, trial_id=reporter) for ref in refs)

    return replace(
        measured,
        evidence=scoped(measured.evidence),
        diagnostics=tuple(
            replace(item, evidence=scoped(item.evidence)) for item in measured.diagnostics
        ),
    )


def _sender_samples(result: Result, direction: Direction) -> tuple[TcpSenderInterval, ...]:
    return tuple(
        TcpSenderInterval(
            item.stream_id,
            item.start_seconds,
            item.end_seconds,
            item.omitted,
            item.tcp.smoothed_rtt_seconds if item.tcp else None,
            item.tcp.send_congestion_window_bytes if item.tcp else None,
            item.retransmits,
            EvidenceRef(f"/intervals/{index}", result.reporting_role),
        )
        for index, item in enumerate(result.intervals)
        if item.direction == direction and item.scope == "stream" and item.observation == "sender"
    )


def _partial_sender(sender: Result, samples: tuple[TcpSenderInterval, ...]) -> bool:
    if any(
        row.stream_id is None
        or row.smoothed_rtt_seconds is None
        or row.send_congestion_window_bytes is None
        or row.retransmits is None
        for row in samples
    ):
        return True
    assert sender.execution is not None  # Validated by _identity.
    parallel = sender.execution.configuration.effective.get("parallel")
    return (
        parallel is not None
        and parallel.state == "verified"
        and len({row.stream_id for row in samples}) != parallel.value
    )


def paired_tcp_diagnostics(
    client: ResultArtifact, *, server: ResultArtifact | None = None
) -> PairedTcpDiagnostics:
    """Combine completed TCP observations offline, without joining clocks or socket IDs.

    An explicit server artifact takes precedence over embedded JSON. A mismatched pair
    raises ValueError. Without usable embedded evidence the client remains available.
    Evidence references use the reporting role as the trial ID and canonical result paths.
    """
    # Artifacts are mutable. Revalidate both public inputs before using their receipts.
    artifact_to_dict(client)
    local = client.result
    method, cookie = _identity(local, "client")
    diagnostics: list[AnalysisDiagnostic] = []
    remote, source = _server_result(local, server, diagnostics)
    if remote is not None:
        remote_method, remote_cookie = _identity(remote, "server")
        if remote_method != method:
            raise ValueError("client and server execution methods differ")
        if cookie is None or remote_cookie is None:
            if server is not None:
                raise ValueError("both endpoint artifacts require a nonempty run cookie")
            diagnostics.append(
                AnalysisDiagnostic("server.unverified", "Missing run cookie prevents pairing.")
            )
            remote, source = None, "unavailable"
        elif cookie != remote_cookie:
            raise ValueError("client and server run cookies differ")

    directions: list[TcpDirectionDiagnostics] = []
    for direction in ("client_to_server", "server_to_client"):
        forward = direction == "client_to_server"
        if (forward and method == "reverse") or (not forward and method == "forward"):
            continue
        sender = local if forward else remote
        samples = _sender_samples(sender, direction) if sender is not None else ()
        if not samples:
            diagnostics.append(
                AnalysisDiagnostic("sender.missing", f"No local sender intervals for {direction}.")
            )
        elif sender is not None and _partial_sender(sender, samples):
            diagnostics.append(
                AnalysisDiagnostic(
                    "sender.partial",
                    f"Some local TCP observations are unavailable for {direction}.",
                    (EvidenceRef("/intervals", "client" if forward else "server"),),
                )
            )
        # The client also reports a remote forward summary. Use it only when
        # no server is available, and label the endpoint that supplied it.
        reporter: ReportingRole = "client"
        if forward and remote is not None:
            try:
                rate = _throughput(remote, direction, "server")
                reporter = "server"
            except ValueError:
                if source != "embedded":
                    raise
                diagnostics.append(
                    AnalysisDiagnostic(
                        "receiver.unusable",
                        "Invalid embedded receiver rate. Using the client's receiver summary.",
                        (EvidenceRef("/flows", "server"),),
                    )
                )
                rate = _throughput(local, direction, "client")
        else:
            rate = _throughput(local, direction, "client")
        directions.append(
            TcpDirectionDiagnostics(
                direction,
                "client" if forward else "server",
                samples,
                reporter,
                rate,
            )
        )

    cpu = tuple(
        replace(item, evidence_paths=item.evidence_paths.copy())
        for result in (local, remote)
        if result is not None
        for item in result.cpu
        if item.locality == "local" and item.endpoint == result.reporting_role
    )
    for endpoint in (local, remote):
        if endpoint is not None and not any(
            item.endpoint == endpoint.reporting_role and item.total_percent is not None
            for item in cpu
        ):
            diagnostics.append(
                AnalysisDiagnostic(
                    "cpu.unavailable",
                    f"Local {endpoint.reporting_role} CPU total is unavailable.",
                    (EvidenceRef("/cpu", endpoint.reporting_role),),
                )
            )
    return PairedTcpDiagnostics(method, source, tuple(directions), cpu, tuple(diagnostics))


__all__ = [
    "PairedTcpDiagnostics",
    "TcpDirectionDiagnostics",
    "TcpSenderInterval",
    "paired_tcp_diagnostics",
]
