"""Typed facade (mirror of ``apex_bus::bus``)."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass

from .codec import (HDR_CONTENT_TYPE, HDR_DLQ_REASON, HDR_DLQ_SUBJECT, HDR_KIND, HDR_MSG_ID, HDR_PRODUCED_NS,
                    HDR_TRACEPARENT, MSGPACK, DecodeError, decode, encode, header)
from .models import Envelope, idempotency_key
from .topology import Topology
from .transport import ConsumerSpec, Delivery, PublishAck

log = logging.getLogger(__name__)


class Bus:
    def __init__(self, transport, topology: Topology, *, content_type: str = MSGPACK,
                 namespace: str | None = None, publish_retries: int = 3):
        self.transport = transport
        self.topology = topology
        self.content_type = content_type
        self.namespace = namespace
        self.publish_retries = publish_retries

    @property
    def backend(self) -> str:
        return self.transport.name

    def subject(self, logical: str) -> str:
        return f"{self.namespace}.{logical}" if self.namespace else logical

    def stream(self, logical: str) -> str:
        if not self.namespace:
            return logical
        tag = "".join(c.upper() if c.isalnum() else "_" for c in self.namespace)
        return f"{tag}_{logical}"

    def dlq_subject(self, wire_subject: str) -> str:
        logical = wire_subject
        if self.namespace and wire_subject.startswith(self.namespace + "."):
            logical = wire_subject[len(self.namespace) + 1:]
        return self.subject(f"apex.dlq.{logical}")

    async def ensure_topology(self) -> None:
        await self.transport.ensure_topology(self.topology)

    async def publish(self, subject: str, env: Envelope) -> PublishAck:
        body = encode(env.to_wire(), self.content_type)
        headers = {
            HDR_CONTENT_TYPE: self.content_type,
            HDR_TRACEPARENT: env.trace.to_traceparent(),
            HDR_KIND: env.kind,
            HDR_PRODUCED_NS: str(env.produced_ns),
        }
        return await self.publish_bytes(subject, env.key, headers, body)

    async def publish_bytes(self, subject: str, msg_id: str, headers: dict[str, str], payload: bytes) -> PublishAck:
        attempt = 0
        while True:
            try:
                return await self.transport.publish(subject, msg_id, headers, payload)
            except (ConnectionError, TimeoutError, OSError) as exc:
                if attempt >= self.publish_retries:
                    raise
                attempt += 1
                log.warning("publish to %s failed (%s); retrying with the same idempotency key", subject, exc)
                await asyncio.sleep(0.025 * (2 ** attempt))

    async def dead_letter(self, subject: str, entry_id: str, headers: dict[str, str], payload: bytes, reason: str) -> PublishAck:
        h = {k: v for k, v in headers.items() if k.lower() != HDR_MSG_ID.lower()}
        h[HDR_DLQ_REASON] = reason[:512]
        h[HDR_DLQ_SUBJECT] = subject
        return await self.publish_bytes(self.dlq_subject(subject), idempotency_key("dlq", subject, entry_id), h, payload)

    async def subscribe(self, spec: ConsumerSpec, kind: str | None = None) -> "TypedSubscription":
        return TypedSubscription(self, await self.transport.subscribe(spec), kind)

    async def close(self) -> None:
        await self.transport.close()


@dataclass
class Received:
    envelope: Envelope
    subject: str
    delivered: int
    stream_sequence: int
    entry_id: str
    _delivery: Delivery
    _bus: Bus

    @property
    def is_redelivery(self) -> bool:
        return self.delivered > 1

    async def ack(self) -> None:
        await self._delivery.ack()

    async def nak(self, delay: float | None = None) -> None:
        await self._delivery.nak(delay)

    async def in_progress(self) -> None:
        await self._delivery.in_progress()

    async def term(self) -> None:
        await self._delivery.term()

    async def dead_letter(self, reason: str) -> None:
        d = self._delivery
        await self._bus.dead_letter(self.subject, self.entry_id, d.headers, d.payload, reason)
        await d.term()


class TypedSubscription:
    """Yields envelopes of ``kind`` (or of any kind when ``kind`` is None). Other kinds
    are acked and skipped; undecodable messages are dead-lettered."""

    def __init__(self, bus: Bus, inner, kind: str | None):
        self._bus, self._inner, self._kind = bus, inner, kind

    async def next(self, timeout: float | None = None) -> Received | None:
        loop = asyncio.get_running_loop()
        end = None if timeout is None else loop.time() + timeout
        while True:
            remaining = None if end is None else max(0.0, end - loop.time())
            d = await self._inner.next(remaining)
            if d is None:
                return None
            hk = header(d.headers, HDR_KIND)
            if self._kind and hk and hk != self._kind:
                await d.ack()
                continue
            try:
                env = Envelope.from_wire(decode(d.payload, d.headers))
            except (DecodeError, KeyError, TypeError, ValueError) as exc:
                log.warning("dead-lettering poison message on %s: %s", d.subject, exc)
                await self._bus.dead_letter(d.subject, d.entry_id, d.headers, d.payload, f"decode: {exc}")
                await d.term()
                continue
            if self._kind and env.kind != self._kind:
                await d.ack()
                continue
            return Received(env, d.subject, d.delivered, d.stream_sequence, d.entry_id, d, self._bus)

    async def close(self) -> None:
        await self._inner.close()
