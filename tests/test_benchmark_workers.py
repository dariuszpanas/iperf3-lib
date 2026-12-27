"""Benchmark the actual worker pipes without timing thresholds in CI."""

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import benchmark_workers as bench


def test_distribution_keeps_unobserved_and_reversed_events():
    """Signed differences and missing timestamps must survive reduction."""
    assert bench._delta_ms(10_000_000, 9_000_000) == -1
    assert bench._delta_ms(None, 20) is None
    assert bench._distribution([None]) == {
        "n": 0,
        "missing": 1,
        "min": None,
        "median": None,
        "p95": None,
        "max": None,
    }
    stats = bench._distribution([*range(-10, 10), None])
    assert stats == {"n": 20, "missing": 1, "min": -10, "median": -0.5, "p95": 8, "max": 9}


def test_idle_uses_only_the_shared_silent_interval():
    """Do not charge worker launch and delivery skew to idle time."""
    first = SimpleNamespace(ready_sent_ns=0, ready_ns=8_000_000)
    second = SimpleNamespace(ready_sent_ns=10_000_000, ready_ns=21_000_000)
    assert bench._quiet_window([second, first], 100) == (21_000_000, 100_000_000)
    with pytest.raises(RuntimeError, match="no common"):
        bench._quiet_window([first, second], 20)
    second.ready_sent_ns = None
    with pytest.raises(RuntimeError, match="readiness"):
        bench._quiet_window([first, second], 100)


def test_summary_separates_roles_and_discards_warmup():
    """A warmup or the peer's lifecycle must never count toward client percentiles."""

    def batch(warmup, client):
        return {
            "warmup": warmup,
            "workers": [
                {"role": "server", "metrics": {"latency": 3}},
                {"role": "client", "metrics": {"latency": client}},
            ],
        }

    batches = [batch(True, 1000), batch(False, 5), batch(False, None)]
    assert bench._summary(batches, "client")["latency"]["median"] == 5
    assert bench._summary(batches, "client")["latency"]["missing"] == 1
    assert bench._summary(batches, "server")["latency"]["n"] == 2


def _profile(workload, widths):
    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "scripts.benchmark_workers",
            "--workload",
            workload,
            "--widths",
            *map(str, widths),
            "--warmup",
            "1",
            "--repeat",
            "1",
            "--idle-ms",
            "500",
        ],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        text=True,
        timeout=100,
    )
    assert completed.returncode == 0, completed.stderr
    report = json.loads(completed.stdout)
    assert report["workload"] == workload and report["python"]
    assert {(c["width"], c["outcome"]) for c in report["cases"]} == {
        (width, outcome) for width in widths for outcome in ("completed", "cancelled", "failed")
    }
    for case in report["cases"]:
        assert [batch["warmup"] for batch in case["batches"]] == [True, False]
        for summary in case["summary"].values():
            assert summary["launch_to_ready_ms"]["n"] == case["width"]
        for batch in case["batches"]:
            assert batch["overlap_ms"] > 0
            resources = batch["resources"]
            assert resources["child_count"] == [0, 0]
            for name in ("fd_count", "pipe_fd_count", "socket_fd_count"):
                assert resources[name][0] == resources[name][1]
            for sample in batch["workers"]:
                assert sample["exit_code"] is not None
                metrics = sample["metrics"]
                if case["outcome"] == "completed":
                    assert sample["last_frame"] == "terminal"
                    assert metrics["terminal_to_reap_ms"] is not None
                    assert metrics["last_frame_to_eof_ms"] is not None
                if case["outcome"] == "cancelled" and sample["role"] == "client":
                    assert metrics["cancel_to_reap_ms"] is not None
    return report["cases"]


@pytest.mark.skipif(sys.platform != "linux", reason="uses Linux worker protection and procfs")
def test_scripted_single_and_multiple_worker_pipes():
    """Exercise real cancellation, abrupt failure and completion without libiperf."""
    for case in _profile("scripted", (1, 2)):
        for batch in case["batches"]:
            assert len(batch["workers"]) == case["width"]
            assert batch["idle_ms"] > 0
            for sample in batch["workers"]:
                assert sample["native_version"] == "scripted"
                assert sample["metrics"]["ready_delivery_ms"] is not None
                for name in ("reader_retries", "owner_polls", "inbox_timeouts"):
                    count = sample["idle_counts"][name]
                    assert sample["metrics"][f"{name}_per_idle_second"] == pytest.approx(
                        count * 1000 / batch["idle_ms"]
                    )
                if case["outcome"] == "failed":
                    assert sample["exit_code"] == 17
                    assert sample["metrics"]["terminal_to_reap_ms"] is None


@pytest.mark.integration
@pytest.mark.skipif(sys.platform != "linux", reason="uses Linux worker protection and procfs")
def test_native_loopback_worker_measurement():
    """Check actual receiver counters, positive traffic before cancel and server policy rejection."""
    for case in _profile("loopback", (2,)):
        for batch in case["batches"]:
            evidence = batch["loopback"]
            assert evidence["listeners_after"] == 0 and evidence["ports_rebound"] == 2
            assert len(batch["workers"]) == 4
            for worker in batch["workers"]:
                assert worker["native_version"] not in (None, "scripted")
                assert worker["metrics"]["ready_delivery_ms"] is None
            if case["outcome"] == "completed":
                assert all(client["receiver_bytes"] > 0 for client in evidence["clients"])
            elif case["outcome"] == "cancelled":
                assert all(client["active_bytes"] > 0 for client in evidence["clients"])
            else:
                assert all(server["error_match"] for server in evidence["servers"])
