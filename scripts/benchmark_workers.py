"""Profile the Linux worker lifecycle with real pipes and optional loopback TCP.

Run from the repository root with python -m scripts.benchmark_workers.
No changes to worker polling, timeouts, protocols or process ownership are made.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.metadata
import json
import math
import os
import platform
import statistics
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from iperf3_lib import _execution, _ipc
from iperf3_lib._cancellation import _run_async

from . import qualify_soak as soak
from ._worker_loopback import WORKLOAD, run_loopback
from ._worker_probe import Trace, observe

_OUTCOMES = ("completed", "cancelled", "failed")
_TIMEOUT = 10.0


def _delta_ms(start: int | None, end: int | None) -> float | None:
    return None if start is None or end is None else (end - start) / 1e6


def _distribution(values) -> dict[str, Any]:
    """Retain missing phases in the denominator and use a nearest-rank p95."""
    observed = sorted(value for value in values if value is not None)
    n = len(observed)
    return {
        "n": n,
        "missing": len(values) - n,
        "min": observed[0] if n else None,
        "median": statistics.median(observed) if n else None,
        "p95": observed[math.ceil(0.95 * n) - 1] if n else None,
        "max": observed[-1] if n else None,
    }


def _summary(batches, role):
    rows = [
        row
        for batch in batches
        if not batch["warmup"]
        for row in batch["workers"]
        if row["role"] == role
    ]
    return {
        name: _distribution([row["metrics"][name] for row in rows]) for name in rows[0]["metrics"]
    }


async def _scripted(traces: list[Trace], width: int, outcome: str, idle_ms: int):
    def invoke(control):
        return _execution.run_worker("client", {}, timeout=_TIMEOUT, _control=control)

    tasks = [asyncio.create_task(_run_async(invoke)) for _ in range(width)]
    try:
        if outcome == "cancelled":
            await soak._wait_until(
                lambda: len(traces) == width and all(t.ready_ns is not None for t in traces),
                "scripted workers did not become ready",
            )
            await asyncio.sleep(idle_ms / 1000)
            for task in tasks:
                task.cancel()
        results = await asyncio.gather(*tasks, return_exceptions=True)
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    for result in results:
        if outcome == "completed" and not isinstance(result, BaseException) and result.ok:
            continue
        if outcome == "cancelled" and isinstance(result, asyncio.CancelledError):
            continue
        if (
            outcome == "failed"
            and isinstance(result, _ipc.IPCError)
            and "without completing" in str(result)
        ):
            continue
        raise RuntimeError(f"unexpected scripted {outcome} result: {result!r}")


def _quiet_window(traces: list[Trace], idle_ms: int) -> tuple[int, int]:
    # Every child flushes ready then sleeps. Start only when *all* ready
    # receipts have been validated, and stop before any sleep can end.
    ready = [t.ready_ns for t in traces if t.ready_ns is not None]
    sent = [t.ready_sent_ns for t in traces if t.ready_sent_ns is not None]
    if len(ready) != len(traces) or len(sent) != len(traces):
        raise RuntimeError("missing scripted readiness")
    start, end = max(ready), min(sent) + idle_ms * 1_000_000
    if end <= start:
        raise RuntimeError("no common silent interval, increase --idle-ms")
    return start, end


def _sample(t: Trace, quiet: tuple[int, int] | None, outcome: str) -> dict[str, Any]:
    proc = t.process
    # Never poll/wait here. Only the production supervisor may reap a worker.
    if (
        proc.returncode is None
        or t.reaped_ns is None
        or not (proc.stdin and proc.stdin.closed and proc.stdout and proc.stdout.closed)
        or soak.process_identity_matches(proc.pid, t.start_ticks)
    ):
        raise RuntimeError(f"worker {proc.pid} or its pipes survived cleanup")
    if t.ready_ns is None or t.last_frame_ns is None:
        raise RuntimeError("worker did not supply readiness evidence")
    if t.role == "client" and (outcome == "cancelled") != (t.cancel_ns is not None):
        raise RuntimeError("unexpected cancellation state")
    if quiet and outcome == "failed" and proc.returncode != 17:
        raise RuntimeError("scripted failure did not exit as intended")
    if outcome == "completed" or (not quiet and outcome == "failed"):
        if t.terminal_ns is None or t.eof_ns is None or proc.returncode != 0:
            raise RuntimeError("missing clean transport completion")
    metrics = {
        "spawn_ms": _delta_ms(t.launch_ns, t.spawn_ns),
        "launch_to_ready_ms": _delta_ms(t.launch_ns, t.ready_ns),
        "ready_delivery_ms": _delta_ms(t.ready_sent_ns, t.ready_ns),
        "last_frame_to_eof_ms": _delta_ms(t.last_frame_ns, t.eof_ns),
        "terminal_to_reap_ms": _delta_ms(t.terminal_ns, t.reaped_ns),
        "cancel_to_reap_ms": _delta_ms(t.cancel_ns, t.reaped_ns),
        # Independent observation paths. A negative value is meaningful.
        "eof_to_reap_ms": _delta_ms(t.eof_ns, t.reaped_ns),
    }
    counts = {}
    if quiet:
        start, end = quiet
        for name in ("reader_retries", "owner_polls", "inbox_timeouts"):
            count = sum(start <= ns < end for ns in getattr(t, name))
            counts[name] = count
            metrics[f"{name}_per_idle_second"] = count * 1e9 / (end - start)
    return {
        "pid": proc.pid,
        "start_ticks": t.start_ticks,
        "role": t.role,
        "native_version": t.native_version,
        "last_frame": t.last_kind,
        "exit_code": proc.returncode,
        "metrics": metrics,
        "idle_counts": counts,
    }


def _resources():
    sample = soak.snapshot_proc_resources(os.getpid())
    if sample["children"]:
        raise RuntimeError("benchmark requires an isolated parent with no residual children")
    return sample


async def _batch(workload: str, width: int, outcome: str, idle_ms: int):
    scripted = workload == "scripted"
    command = None
    if scripted:
        python, bootstrap, parent = _execution._worker_command()
        worker = Path(__file__).with_name("_scripted_worker.py")
        command = [python, str(worker), bootstrap, parent, outcome, str(idle_ms)]
    before = _resources()
    cpu = time.process_time_ns()
    evidence = None
    with observe(command) as traces:
        if scripted:
            await _scripted(traces, width, outcome, idle_ms)
        else:
            evidence = await run_loopback(width, outcome)
    cpu_ms = (time.process_time_ns() - cpu) / 1e6
    expected = {"client": width} if scripted else {"server": width, "client": width}
    if Counter(t.role for t in traces) != expected:
        raise RuntimeError("missing or unexpected isolated worker")
    quiet = _quiet_window(traces, idle_ms) if scripted else None
    workers = [_sample(t, quiet, outcome) for t in traces]
    overlap = min(t.reaped_ns for t in traces if t.reaped_ns is not None) - max(
        t.spawn_ns for t in traces
    )
    if overlap <= 0:
        raise RuntimeError("workers did not overlap")
    after = _resources()
    if before["fds"] != after["fds"]:
        raise RuntimeError("parent descriptors changed across a batch")
    return {
        "workers": workers,
        "overlap_ms": overlap / 1e6,
        "idle_ms": _delta_ms(*quiet) if quiet else None,
        "loopback": evidence,
        "parent_cpu_ms": cpu_ms,
        "resources": {
            key: [before[key], after[key]]
            for key in (
                "fd_count",
                "pipe_fd_count",
                "socket_fd_count",
                "child_count",
                "rss_kib",
                "hwm_kib",
            )
        },
    }


async def _profile(args):
    loop = asyncio.get_running_loop()
    # Servers occupy executor threads while waiting for each client.
    loop.set_default_executor(ThreadPoolExecutor(max_workers=2 * max(args.widths)))
    cases = []
    for width in args.widths:
        for outcome in _OUTCOMES:
            batches = []
            for index in range(args.warmup + args.repeat):
                batch = await _batch(args.workload, width, outcome, args.idle_ms)
                batches.append({"warmup": index < args.warmup, **batch})
            roles = ("client",) if args.workload == "scripted" else ("client", "server")
            cases.append(
                {
                    "width": width,
                    "outcome": outcome,
                    "summary": {role: _summary(batches, role) for role in roles},
                    "batches": batches,
                }
            )
    return {
        "python": platform.python_version(),
        "platform": platform.platform(),
        "package": importlib.metadata.version("iperf3-lib"),
        "protocol_version": _ipc.PROTOCOL_VERSION,
        "clock": "time.monotonic_ns",
        "workload": args.workload,
        "settings": WORKLOAD
        if args.workload == "loopback"
        else {"idle_ms": args.idle_ms, "timeout_seconds": _TIMEOUT, "failure_exit_code": 17},
        "warmup_batches": args.warmup,
        "measured_batches": args.repeat,
        "cases": cases,
    }


def main() -> None:
    """Run bounded independent batches and write a single strict JSON report."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workload", choices=("scripted", "loopback"), default="scripted")
    parser.add_argument("--widths", nargs="+", type=int, choices=range(1, 5), default=[1, 4])
    parser.add_argument("--warmup", type=int, default=1)
    parser.add_argument("--repeat", type=int, default=5)
    parser.add_argument("--idle-ms", type=int, default=300, help="scripted silent period")
    args = parser.parse_args()
    if sys.platform != "linux":
        parser.error("this benchmark requires Linux procfs")
    if len(set(args.widths)) != len(args.widths):
        parser.error("widths must be distinct")
    if not (1 <= args.warmup <= 10 and 1 <= args.repeat <= 100):
        parser.error("use 1–10 warmup batches and 1–100 measured batches")
    if not 100 <= args.idle_ms <= 3000:
        parser.error("idle-ms must be between 100 and 3000")
    print(json.dumps(asyncio.run(_profile(args)), allow_nan=False, sort_keys=True))


if __name__ == "__main__":
    main()
