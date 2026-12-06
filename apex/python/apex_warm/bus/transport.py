"""Backend contract (mirror of ``apex_bus::transport``). Same guarantees as Rust:
at-least-once, publisher idempotency within the duplicate window, bounded
redelivery, competing consumers per durable name."""

from __future__ import annotations

import os
import socket
from dataclasses import dataclass, field
from typing import Awaitable, Callable, Protocol


@dataclass(frozen=True)
class PublishAck:
    stream: str
    sequence: int
    duplicate: bool


@dataclass
class ConsumerSpec:
    stream: str
    durable: str | None
    filter_subjects: list[str] = field(default_factory=list)
    ack_wait: float = 30.0
    max_deliver: int | None = 5
    deliver_policy: str = "all"  # "all" | "new"
    max_ack_pending: int = 1000
    instance: str = field(default_factory=lambda: f"{socket.gethostname()}-{os.getpid()}")
    batch: int = 64


@dataclass
class Delivery:
    subject: str
    headers: dict[str, str]
    payload: bytes
    stream_sequence: int
    entry_id: str
    delivered: int
    ack: Callable[[], Awaitable[None]]
    nak: Callable[[float | None], Awaitable[None]]
    in_progress: Callable[[], Awaitable[None]]
    term: Callable[[], Awaitable[None]]


class Subscription(Protocol):
    async def next(self, timeout: float | None = None) -> Delivery | None: ...

    async def close(self) -> None: ...


class Transport(Protocol):
    name: str

    async def ensure_topology(self, topology) -> None: ...

    async def publish(self, subject: str, msg_id: str, headers: dict[str, str], payload: bytes) -> PublishAck: ...

    async def subscribe(self, spec: ConsumerSpec) -> Subscription: ...

    async def delete_stream(self, name: str) -> None: ...

    async def close(self) -> None: ...
