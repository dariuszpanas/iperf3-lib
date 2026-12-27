"""Scoped Linux parent-side timing probes for the isolated worker benchmark."""

from __future__ import annotations

import os
import queue
import subprocess
import threading
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from time import monotonic_ns
from types import SimpleNamespace
from typing import Literal
from unittest.mock import patch

from iperf3_lib import _execution
from iperf3_lib._cancellation import _ExecutionControl
from scripts.qualify_soak import _stat_identity


@dataclass
class Trace:
    """Parent observations of one owned process, including missing frames and EOF."""

    role: Literal["client", "server"]
    process: subprocess.Popen[bytes]
    start_ticks: int
    launch_ns: int
    spawn_ns: int
    native_version: str | None = None
    ready_sent_ns: int | None = None
    ready_ns: int | None = None
    last_frame_ns: int | None = None
    last_kind: str | None = None
    terminal_ns: int | None = None
    eof_ns: int | None = None
    cancel_ns: int | None = None
    reaped_ns: int | None = None
    reader_retries: list[int] = field(default_factory=list)
    owner_polls: list[int] = field(default_factory=list)
    inbox_timeouts: list[int] = field(default_factory=list)


@contextmanager
def observe(command: list[str] | None = None) -> Generator[list[Trace], None, None]:
    """Trace a batch of workers; settle every operation before leaving the context."""
    traces: list[Trace] = []
    readers: dict[int, Trace] = {}
    controls: dict[_ExecutionControl, Trace] = {}
    cancellations: dict[_ExecutionControl, int] = {}
    local = threading.local()

    def launch(args, **kwargs):
        argv = args if command is None else command
        local.launch_ns = monotonic_ns()
        process = subprocess.Popen(argv, **kwargs)
        local.spawn_ns = monotonic_ns()
        local.process = process
        return process

    class _Responses(_execution._Responses):
        trace: Trace

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            local.responses = self

        def accept(self, item):
            super().accept(item)
            now = monotonic_ns()
            trace = self.trace
            trace.last_frame_ns, trace.last_kind = now, item["type"]
            if item["type"] == "ready":
                trace.native_version = item["producer"]["native_version"]
                trace.ready_sent_ns = item.get("sent_ns")
                trace.ready_ns = now
            elif item["type"] == "terminal":
                trace.terminal_ns = now

    def read(fd, size):
        trace = readers[fd]
        if getattr(local, "retry", False):
            trace.reader_retries.append(monotonic_ns())
        try:
            data = os.read(fd, size)
        except BlockingIOError:
            local.retry = True
            raise
        local.retry = False
        # Decoder.eof() also runs for a terminal frame before the pipe closes.
        if not data and trace.eof_ns is None:
            trace.eof_ns = monotonic_ns()
        return data

    class _Inbox(_execution._Inbox):
        def get(self, timeout):
            try:
                return super().get(timeout)
            except queue.Empty:
                local.responses.trace.inbox_timeouts.append(monotonic_ns())
                raise

    register = _ExecutionControl.register
    request_cancel = _ExecutionControl.request_cancel
    supervise = _ExecutionControl._supervise
    mark_reaped = _ExecutionControl._mark_reaped

    def attach(control, process):
        # Popen, response setup, registration and inbox reads share one calling
        # thread. Bind both other threads before the supervisor starts.
        if getattr(local, "process", None) is not process:
            return register(control, process)
        try:
            stat = Path(f"/proc/{process.pid}/stat").read_bytes()
            trace = Trace(
                local.responses.role,
                process,
                _stat_identity(stat, process.pid)["start_ticks"],
                local.launch_ns,
                local.spawn_ns,
            )
            controls[control] = local.responses.trace = trace
            readers[process.stdout.fileno()] = trace
            if control in cancellations:
                trace.cancel_ns = cancellations[control]
            traces.append(trace)
        finally:
            # Even a procfs error must leave shutdown with the library.
            register(control, process)

    def cancel(control, error=None):
        now = cancellations.setdefault(control, monotonic_ns())
        if control in controls:
            controls[control].cancel_ns = now
        return request_cancel(control, error)

    def owner(control):
        wait = control._stop.wait

        def wait_for_stop(timeout=None):
            stopped = wait(timeout)
            if not stopped and control in controls:
                # Only expiration of this wait leads to a natural supervisor
                # poll. Cleanup's separate poll/terminate/wait path is excluded.
                controls[control].owner_polls.append(monotonic_ns())
            return stopped

        with patch.object(control._stop, "wait", wait_for_stop):
            supervise(control)

    def reaped(control):
        if control in controls:
            controls[control].reaped_ns = monotonic_ns()
        mark_reaped(control)

    # Keep the real standard library intact, including subprocess's own os.read.
    with (
        patch.object(
            _execution, "subprocess", SimpleNamespace(**(vars(subprocess) | {"Popen": launch}))
        ),
        patch.object(_execution, "os", SimpleNamespace(**(vars(os) | {"read": read}))),
        patch.object(_execution, "_Responses", _Responses),
        patch.object(_execution, "_Inbox", _Inbox),
        patch.object(_ExecutionControl, "register", attach),
        patch.object(_ExecutionControl, "request_cancel", cancel),
        patch.object(_ExecutionControl, "_supervise", owner),
        patch.object(_ExecutionControl, "_mark_reaped", reaped),
    ):
        yield traces
