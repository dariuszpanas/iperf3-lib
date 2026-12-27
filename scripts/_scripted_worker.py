"""Quiet, native-free child for the Linux worker transport benchmark only."""

import os
import runpy
import sys
import time


def main() -> None:
    """Use the production lifetime guard before importing the package or reading IPC."""
    bootstrap, parent, outcome, idle_ms = sys.argv[1:]
    runpy.run_path(bootstrap)["protect_parent"](int(parent))

    from iperf3_lib import _ipc

    request = _ipc.read_frame(sys.stdin.buffer)
    if request is None:
        raise RuntimeError("missing request")
    session = _ipc.Session.from_request(request)
    session.validate(request)

    def send(message):
        sys.stdout.buffer.write(session.emit(message))
        sys.stdout.buffer.flush()

    # The parent and Linux child share CLOCK_MONOTONIC. Include framing, pipe
    # delivery and parent validation in the measured ready delivery interval.
    send(
        {
            "type": "ready",
            "pid": os.getpid(),
            "producer": {
                "python_version": sys.version.split()[0],
                "package_version": "scripted",
                "native_version": "scripted",
                "library_selector": {},
            },
            "sent_ns": time.monotonic_ns(),
        }
    )
    if outcome == "cancelled":
        # Well beyond the parent deadline. A normal return here is a failed test.
        time.sleep(30)
        raise RuntimeError("scripted cancellation never arrived")

    time.sleep(int(idle_ms) / 1000)
    if outcome == "failed":
        # Model a native process exiting without a terminal receipt.
        os._exit(17)
    send(
        {
            "type": "result",
            "native_version": "scripted",
            "started_at": 0,
            "completed_at": 1,
            "elapsed": 1,
            "raw": {
                "start": {"test_start": {"protocol": "TCP"}},
                "end": {"sum_received": {"bytes": 10, "seconds": 1, "bits_per_second": 80}},
            },
        }
    )
    send({"type": "terminal", "status": "completed", "runs": 1})


if __name__ == "__main__":
    main()
