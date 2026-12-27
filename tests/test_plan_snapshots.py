"""Async plans must retain detached evidence while the event loop remains responsive."""

import asyncio
import threading

import pytest

from iperf3_lib import concurrent_reports, plan_reports
from iperf3_lib._cancellation import _ExecutionControl
from iperf3_lib.async_trials import arun_plan
from iperf3_lib.concurrent_execution import (
    ConcurrentExecutionPolicy,
    ConcurrentPlanCancelledError,
    ConcurrentPlanCleanupError,
    ConcurrentPlanResult,
    ConcurrentPlanTimeoutError,
)
from iperf3_lib.concurrent_trials import arun_concurrent_plan
from iperf3_lib.config import ClientConfig
from iperf3_lib.exceptions import IperfCleanupError
from iperf3_lib.plan_execution import PlanCancelledError, PlanCleanupError, PlanTimeoutError
from iperf3_lib.result import result_from_iperf_json
from iperf3_lib.trials import PlanBudget, TrialPolicy, prepare_trials


@pytest.mark.asyncio
async def test_report_annotations_resolve_once_across_trials_and_plan_modes(monkeypatch):
    """Only schema metadata is shared across snapshots of different executions."""
    from iperf3_lib import reports

    resolved = []
    original = reports.get_type_hints

    def resolve(model):
        resolved.append(model)
        return original(model)

    reports._model_schema.cache_clear()
    monkeypatch.setattr(reports, "get_type_hints", resolve)
    plan = prepare_trials(
        ClientConfig("localhost", duration=1, rate=800),
        budget=PlanBudget(None, None, stop_after_elapsed_seconds=0),
    )
    first = await arun_plan(plan)
    first.trials[0].spec.config.port = 6000
    second = await arun_concurrent_plan(plan, policy=ConcurrentExecutionPolicy(1, 800))
    assert second.trials[0].spec.config.port == 5201
    assert ClientConfig in resolved
    assert len(resolved) == len(set(resolved))


@pytest.mark.asyncio
@pytest.mark.parametrize("concurrent", [False, True], ids=["sequential", "concurrent"])
@pytest.mark.parametrize(
    "outcome", ["success", "late_cancel", "admission_stop", "cancelled", "timeout", "cleanup"]
)
async def test_snapshot_drains_off_loop_and_preserves_first_outcome(
    monkeypatch, concurrent, outcome
):
    """Cancellation during snapshotting cannot discard trial evidence or a cleanup owner."""
    from iperf3_lib.iperf_client import Client

    plan = prepare_trials(
        ClientConfig("localhost", duration=1, rate=800),
        policy=TrialPolicy(repetitions=1),
        budget=PlanBudget(
            1, 100, stop_after_elapsed_seconds=0 if outcome == "admission_stop" else None
        ),
    )
    deadline = TimeoutError("original deadline")
    cleanup = IperfCleanupError("unconfirmed", control=_ExecutionControl())

    async def execute(self, **kwargs):
        if outcome == "cancelled":
            raise asyncio.CancelledError("original cancellation")
        if outcome == "timeout":
            raise deadline
        if outcome == "cleanup":
            raise cleanup
        return result_from_iperf_json(
            {
                "start": {"test_start": {"protocol": "TCP"}},
                "end": {"sum_received": {"bytes": 100, "seconds": 1}},
            }
        )

    monkeypatch.setattr(Client, "arun", execute)
    if concurrent:
        module, name = concurrent_reports, "snapshot_concurrent_execution"
        operation = arun_concurrent_plan(plan, policy=ConcurrentExecutionPolicy(1, 800), timeout=30)
        cancelled, expired, failed = (
            ConcurrentPlanCancelledError,
            ConcurrentPlanTimeoutError,
            ConcurrentPlanCleanupError,
        )
    else:
        module, name = plan_reports, "snapshot_plan_execution"
        operation = arun_plan(plan, timeout=30)
        cancelled, expired, failed = PlanCancelledError, PlanTimeoutError, PlanCleanupError

    loop, loop_thread = asyncio.get_running_loop(), threading.get_ident()
    entered, release = asyncio.Event(), threading.Event()
    snapshot = getattr(module, name)
    inputs = []
    threads = []

    def gated(execution):
        inputs.append(execution)
        threads.append(threading.current_thread())
        loop.call_soon_threadsafe(entered.set)
        assert threading.get_ident() != loop_thread
        assert release.wait(5), "snapshot gate was never released"
        return snapshot(execution)

    monkeypatch.setattr(module, name, gated)
    task = asyncio.create_task(operation)
    try:
        await asyncio.wait_for(entered.wait(), 5)
        if task.done():
            task.result()
        if outcome != "success":
            for message in ("first late cancellation", "repeated cancellation"):
                task.cancel(message)
                await asyncio.sleep(0)
                assert not task.done()
    finally:
        release.set()

    done, _ = await asyncio.wait((task,), timeout=5)
    assert task in done
    assert all(not thread.is_alive() for thread in threads)
    if outcome == "success":
        result = task.result()
        assert result.execution_success
    else:
        expected = {"timeout": expired, "cleanup": failed}.get(outcome, cancelled)
        with pytest.raises(expected) as caught:
            task.result()
        result = caught.value.partial_result
        if outcome == "cleanup":
            assert isinstance(caught.value, (PlanCleanupError, ConcurrentPlanCleanupError))
            assert caught.value.cleanup_errors[0] is cleanup
            assert not result.cleanup_confirmed
        elif outcome == "timeout":
            assert caught.value.__cause__ is deadline
        elif outcome == "admission_stop":
            assert result.stop_reason == "elapsed_admission_limit"
            assert result.trials[0].status == "not_run"
            assert caught.value.args == ("first late cancellation",)
            if concurrent:
                assert isinstance(result, ConcurrentPlanResult)
                assert result.termination_reason == "cancelled"
                assert result.termination_offset_seconds == result.elapsed_seconds
        else:
            assert result.stop_reason == "cancelled"
            assert caught.value.args == (
                "original cancellation" if outcome == "cancelled" else "first late cancellation",
            )
    assert snapshot(result) == result
    if outcome in ("success", "late_cancel"):
        record = result.trials[0]
        assert record.status == "completed" and record.artifact is not None
        inputs[0].trials[0].artifact.result.raw["end"].clear()
        assert record.artifact.result.raw["end"] == {"sum_received": {"bytes": 100, "seconds": 1}}


@pytest.mark.asyncio
async def test_snapshot_submission_failure_preserves_cleanup_owner(monkeypatch):
    """Report thread startup failure still leaves the original process owner accessible."""
    from iperf3_lib.iperf_client import Client

    failure = IperfCleanupError("unconfirmed", control=_ExecutionControl())

    async def execute(self, **kwargs):
        raise failure

    def reject(*args, **kwargs):
        raise RuntimeError("cannot start thread")

    monkeypatch.setattr(Client, "arun", execute)
    monkeypatch.setattr(threading.Thread, "start", reject)
    plan = prepare_trials(ClientConfig("localhost", duration=1), budget=PlanBudget(None, None))
    with pytest.raises(PlanCleanupError) as caught:
        await arun_plan(plan)
    assert caught.value.cleanup_errors == (failure,)
    assert caught.value.partial_result.trials[0].status == "cleanup_failed"
