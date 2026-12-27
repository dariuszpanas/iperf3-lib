"""Compare v2 report export and readback without loading libiperf or opening sockets.

Run with uv run --frozen python scripts/benchmark_plan_export.py. A stub client
replays a libiperf 3.22 bidirectional result. The interrupted case cancels the
penultimate trial after one interval and leaves the final trial unstarted.
"""

from __future__ import annotations

import argparse
import asyncio
import gc
import inspect
import json
import platform
import statistics
import time
import tracemalloc
from collections.abc import Callable
from pathlib import Path
from unittest.mock import patch

from iperf3_lib import Client, ClientConfig, NativeEvent
from iperf3_lib.async_trials import arun_plan
from iperf3_lib.plan_execution import PlanCancelledError, PlanExecutionResult
from iperf3_lib.plan_reports import (
    adumps_plan_execution,
    dumps_plan_execution,
    dumps_plan_report,
    loads_plan_report,
    plan_report_from_execution,
)
from iperf3_lib.result import result_from_iperf_json
from iperf3_lib.trials import PlanBudget, TrialPolicy, prepare_trials

_FIXTURE = (
    Path(__file__).resolve().parents[1] / "tests/fixtures/native/3.22/tcp-bidirectional-client.json"
)


async def _history(count: int, interrupted: bool) -> PlanExecutionResult:
    raw = json.loads(_FIXTURE.read_bytes())
    result = result_from_iperf_json(raw, reporting_role="client")
    assert result.ok and result.bidirectional
    plan = prepare_trials(
        ClientConfig("127.0.0.1", duration=1, rate=4_000_000, parallel=2, bidirectional=True),
        policy=TrialPolicy(repetitions=count),
        budget=PlanBudget(None, None),
    )
    calls = 0

    async def replay(self, *, timeout, on_event):
        nonlocal calls
        calls += 1
        if interrupted and calls == count - 1:
            on_event(NativeEvent("interval", raw["intervals"][0], 1, 1.0))
            raise asyncio.CancelledError("offline interruption")
        return result

    with patch.object(Client, "arun", replay):
        try:
            execution = await arun_plan(plan)
        except PlanCancelledError as error:
            assert interrupted
            execution = error.partial_result
    expected = ["completed"] * count
    if interrupted:
        expected[-2:] = ["cancelled", "not_run"]
        assert execution.trials[-2].partial_events
    assert [trial.status for trial in execution.trials] == expected
    return execution


async def _measure(operation: Callable[[], object], expected: object, repeat: int) -> dict:
    async def invoke():
        output = operation()
        return await output if inspect.isawaitable(output) else output

    # Check each warmed path against the same history, outside the timed section.
    warmup = await invoke()
    assert warmup == expected
    del warmup
    loop = asyncio.get_running_loop()
    elapsed, longest, ticks = [], [], []

    def tick():
        nonlocal last, timer
        now = time.perf_counter()
        gaps.append(now - last)
        last = now
        timer = loop.call_later(0.001, tick)

    for _ in range(repeat):
        gc.collect()
        gaps = []
        timer = loop.call_later(0.001, tick)
        started = last = time.perf_counter()
        try:
            value = await invoke()
            ended = time.perf_counter()
        finally:
            timer.cancel()
        elapsed.append(ended - started)
        ticks.append(len(gaps))
        # Include both boundaries. A blocking call with no ticks is one long gap.
        gaps.append(ended - last)
        longest.append(max(gaps))
        del value

    gc.collect()
    tracemalloc.start()
    try:
        await invoke()
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    return {
        "median_ms": round(statistics.median(elapsed) * 1000, 3),
        "median_max_loop_gap_ms": round(statistics.median(longest) * 1000, 3),
        "median_loop_ticks": statistics.median(ticks),
        "peak_kib": round(peak / 1024, 1),
    }


async def _case(count: int, interrupted: bool, repeat: int) -> None:
    execution = await _history(count, interrupted)
    report = plan_report_from_execution(execution)
    text = dumps_plan_report(report)
    assert dumps_plan_report(loads_plan_report(text)) == text
    record = {
        "case": "interrupted" if interrupted else "completed",
        "trials": count,
        "bytes": len(text.encode("utf-8")),
        "build": await _measure(lambda: plan_report_from_execution(execution), report, repeat),
        "encode": await _measure(lambda: dumps_plan_report(report), text, repeat),
        "build_and_encode": await _measure(
            lambda: dumps_plan_report(plan_report_from_execution(execution)), text, repeat
        ),
        "direct": await _measure(lambda: dumps_plan_execution(execution), text, repeat),
        "async": await _measure(lambda: adumps_plan_execution(execution), text, repeat),
        "readback": await _measure(lambda: loads_plan_report(text), report, repeat),
    }
    print(json.dumps(record, allow_nan=False), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trials", type=int, default=50)
    parser.add_argument("--repeat", type=int, default=5)
    args = parser.parse_args()
    if not 3 <= args.trials <= 1000 or args.repeat < 1:
        parser.error("use 3–1000 trials and at least one repeat")
    print(
        json.dumps(
            {
                "python": platform.python_version(),
                "platform": platform.system(),
                "fixture": _FIXTURE.name,
                "native_version": "3.22",
                "repeat": args.repeat,
                "loop_timer_ms": 1,
                "memory": "separate tracemalloc peak per operation",
            }
        ),
        flush=True,
    )
    for interrupted in (False, True):
        asyncio.run(_case(args.trials, interrupted, args.repeat))
