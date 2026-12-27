"""Reproduce offline stream analysis costs with Python and the package under test.

Run from the repository root with uv run --frozen python scripts/benchmark_streams.py.
Fixture preparation and memory tracing are outside the timed region.
"""

from __future__ import annotations

import gc
import json
import platform
import statistics
import time
import tracemalloc
from collections.abc import Callable

from iperf3_lib.analysis import stream_balance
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


if __name__ == "__main__":
    print(json.dumps({"python": platform.python_version(), "platform": platform.system()}))
    for streams in (1, 8, 32, 128):
        _balance(streams, 100)
    for streams in (8, 32):
        _balance(streams, 12_800 // streams)
