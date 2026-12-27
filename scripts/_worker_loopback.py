"""Bounded Linux loopback traffic for the worker benchmark."""

from __future__ import annotations

import asyncio
import socket
from contextlib import ExitStack
from typing import TYPE_CHECKING, Any

from scripts.qualify_soak import (
    _assert_port_released,
    _positive_interval_bytes,
    _wait_until,
    port_has_tcp_listener,
)

if TYPE_CHECKING:
    from iperf3_lib import NativeEvent, Result

WORKLOAD: dict[str, Any] = {
    "host": "127.0.0.1",
    "protocol": "tcp",
    "rate_bps": 500_000,
    "block_bytes": 4096,
    "interval_seconds": 0.25,
    "duration_seconds": 1,
    "cancel_duration_seconds": 30,
    "rejection_limit_bps": 100_000,
    "rejection_window_seconds": 1,
    "server_timeout_seconds": 18,
    "client_timeout_seconds": 10,
    "listener_timeout_seconds": 8,
    "traffic_timeout_seconds": 6,
}


def _reserve_ports(width: int) -> list[int]:
    # Keep all reservations until the kernel has selected every distinct port.
    with ExitStack() as stack:
        sockets = [stack.enter_context(socket.socket()) for _ in range(width)]
        for sock in sockets:
            sock.bind((WORKLOAD["host"], 0))
        return [sock.getsockname()[1] for sock in sockets]


class _Endpoint:
    def __init__(self, port: int):
        self.port = port
        self.active_bytes = 0
        self.active = asyncio.Event()
        self.loop = asyncio.get_running_loop()

    def observe(self, event: NativeEvent) -> None:
        count = _positive_interval_bytes(event.kind, event.data)
        if count:
            self.active_bytes += count
            if self.active_bytes == count:
                self.loop.call_soon_threadsafe(self.active.set)

    def evidence(self, task: asyncio.Task[Result]) -> dict[str, Any]:
        result = None if task.cancelled() else task.result()
        receiver = result.end.sum_received if result and result.end else None
        if result and (
            not result.execution or result.ok != (result.execution.status == "completed")
        ):
            raise RuntimeError(f"inconsistent native status on port {self.port}")
        return {
            "port": self.port,
            "status": result.execution.status if result and result.execution else "cancelled",
            "receiver_bytes": receiver.bytes if receiver else None,
            "active_bytes": self.active_bytes,
            "error_match": (
                "larger than server limit" in result.error.lower()
                if result and result.error
                else None
            ),
        }


async def run_loopback(width: int, outcome: str) -> dict:
    """Run one simultaneous wave of independent TCP pairs and verify listener release."""
    if type(width) is not int or not 1 <= width <= 4:
        raise ValueError("loopback width must be between 1 and 4")
    if outcome not in ("completed", "failed", "cancelled"):
        raise ValueError("unknown loopback outcome")

    from iperf3_lib import Client, ClientConfig, Server, ServerConfig

    ports = _reserve_ports(width)
    listeners = [_Endpoint(port) for port in ports]
    senders = [_Endpoint(port) for port in ports]
    servers, clients = [], []
    reject = outcome == "failed"
    cancel = outcome == "cancelled"

    def ready() -> bool:
        if any(task.done() for task in servers):
            raise RuntimeError("server exited before client startup")
        return all(port_has_tcp_listener(port) for port in ports)

    # TaskGroup drains all peers on timeout, setup errors and external cancellation.
    async with asyncio.TaskGroup() as group:
        for listener in listeners:
            config = ServerConfig(
                bind_address=WORKLOAD["host"],
                port=listener.port,
                interval_seconds=WORKLOAD["interval_seconds"],
                bitrate_limit_bps=WORKLOAD["rejection_limit_bps"] if reject else None,
                bitrate_limit_interval_seconds=WORKLOAD["rejection_window_seconds"]
                if reject
                else None,
            )
            operation = Server(config=config).aserve_once(
                timeout=WORKLOAD["server_timeout_seconds"], on_event=listener.observe
            )
            servers.append(group.create_task(operation))
        await _wait_until(
            ready, "loopback listener timeout", timeout=WORKLOAD["listener_timeout_seconds"]
        )
        for sender in senders:
            request = ClientConfig(
                WORKLOAD["host"],
                port=sender.port,
                protocol=WORKLOAD["protocol"],
                rate=WORKLOAD["rate_bps"],
                blksize=WORKLOAD["block_bytes"],
                duration=WORKLOAD["cancel_duration_seconds" if cancel else "duration_seconds"],
                interval_seconds=WORKLOAD["interval_seconds"],
            )
            clients.append(
                group.create_task(
                    Client(request).arun(
                        timeout=WORKLOAD["client_timeout_seconds"], on_event=sender.observe
                    )
                )
            )
        if cancel:
            async with asyncio.timeout(WORKLOAD["traffic_timeout_seconds"]):
                for sender in senders:
                    await sender.active.wait()
            for task in clients:
                if not task.cancel():
                    raise RuntimeError("client exited before active cancellation")

    for port in ports:
        _assert_port_released(port)
    client_rows = [s.evidence(t) for s, t in zip(senders, clients, strict=True)]
    server_rows = [s.evidence(t) for s, t in zip(listeners, servers, strict=True)]
    for client, server in zip(client_rows, server_rows, strict=True):
        if client["status"] != outcome or server["status"] == "cancelled":
            raise RuntimeError(f"unexpected loopback outcome: {client}, {server}")
        if reject and (server["status"] != "failed" or not server["error_match"]):
            raise RuntimeError(f"missing native bitrate rejection: {server}")
        if outcome == "completed" and any(
            row["status"] != "completed" or not row["receiver_bytes"] for row in (client, server)
        ):
            raise RuntimeError(f"missing receiver measurements: {client}, {server}")
    return {
        "ports": ports,
        "clients": client_rows,
        "servers": server_rows,
        "listeners_after": 0,
        "ports_rebound": len(ports),
    }
