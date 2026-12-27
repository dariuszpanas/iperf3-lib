"""Reproduce offline stream analysis and live event costs with the package under test.

Run from the repository root with uv run --frozen python scripts/benchmark_streams.py.
Fixture preparation and memory tracing are outside the timed region.
"""

from __future__ import annotations

import argparse
import gc
import json
import platform
import statistics
import time
import tracemalloc
from collections.abc import Callable
from pathlib import Path

from iperf3_lib._live_event_types import LiveProjector, live_event_size
from iperf3_lib.analysis import stream_balance
from iperf3_lib.events import IntervalPayload
from iperf3_lib.result import result_from_iperf_json


def _measure(operation: Callable[[], object], *, batch: int = 1) -> dict[str, float]:
    operation()
    samples = []
    for _ in range(5):
        gc.collect()
        started = time.perf_counter_ns()
        for _ in range(batch):
            operation()
        samples.append((time.perf_counter_ns() - started) / batch / 1e6)
    gc.collect()
    tracemalloc.start()
    try:
        operation()
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    return {"median_ms": round(statistics.median(samples), 4), "peak_kib": round(peak / 1024, 1)}


def _balance(streams: int, count: int) -> None:
    raw = {
        "start": {"test_start": {"protocol": "UDP", "reverse": 1, "num_streams": streams}},
        "end": {"sum_received": {"bytes": streams * count * 1000, "seconds": count}},
        "intervals": [
            {
                "streams": [
                    {
                        "socket": index + 5,
                        "sender": False,
                        "bytes": 1000,
                        "seconds": 1,
                        "bits_per_second": 8000,
                        "start": second,
                        "end": second + 1,
                        "omitted": False,
                    }
                    for index in range(streams)
                ]
            }
            for second in range(count)
        ],
    }
    result = result_from_iperf_json(raw, reporting_role="client")

    def analyze():
        return stream_balance(
            result, direction="server_to_client", observation="receiver", source="intervals"
        )

    check = analyze()
    assert check.quality == "complete" and check.valid_streams == streams
    assert check.jain_fairness_index == 1
    measurements = _measure(analyze)
    print(json.dumps({"case": "balance", "streams": streams, "per_stream": count, **measurements}))


def _events(streams: int) -> None:
    raw = json.loads(Path("tests/fixtures/native/3.22/tcp-forward-client.json").read_bytes())
    start = raw["start"]
    start["test_start"]["num_streams"] = streams
    start["connected"] = [
        dict(start["connected"][0], socket=6 + i, local_port=40000 + i) for i in range(streams)
    ]
    interval = raw["intervals"][0]
    template = interval["streams"][0]
    interval["streams"] = [dict(template, socket=6 + i) for i in range(streams)]
    for field in ("bytes", "bits_per_second"):
        interval["sum"][field] = template[field] * streams

    projector = LiveProjector("client")
    sequence = 0

    def project(kind="interval", data=interval):
        nonlocal sequence
        sequence += 1
        message = {
            "type": "live_event",
            "kind": kind,
            "data": data,
            "request_id": "a" * 32,
            "worker_id": "b" * 32,
            "run_index": 1,
            "capture_sequence": sequence,
            "arrival_offset_seconds": 2.5,
            "time": 1900000000.0,
        }
        return projector.project(message, delivery_sequence=sequence)

    project("native_start", start)
    first, second = project(), project()
    assert isinstance(first.payload, IntervalPayload)
    assert len(first.payload.measurements) >= streams

    def cold_size():
        # Alternate identities to exercise cache misses on older revisions.
        live_event_size(first)
        live_event_size(second)

    def project_and_size():
        # Include the immediate size lookup used for consumer queue admission.
        return live_event_size(project())

    sizes = _measure(cold_size, batch=6)
    sizes["median_ms"] /= 2
    print(
        json.dumps(
            {
                "case": "events",
                "streams": streams,
                "bytes": live_event_size(first),
                "projection": _measure(project, batch=12),
                "cold_size": sizes,
                "projection_and_queue_size": _measure(project_and_size, batch=12),
            }
        )
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--events", action="store_true", help="benchmark typed event projection")
    args = parser.parse_args()
    print(json.dumps({"python": platform.python_version(), "platform": platform.system()}))
    for streams in (1, 8, 32, 128):
        if args.events:
            _events(streams)
        else:
            _balance(streams, 100)
    if not args.events:
        for streams in (8, 32):
            _balance(streams, 12_800 // streams)
