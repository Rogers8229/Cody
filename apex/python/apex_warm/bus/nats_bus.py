"""NATS JetStream backend (mirror of ``apex_bus::nats``)."""

from __future__ import annotations

import asyncio
import logging

import nats
from nats.errors import TimeoutError as NatsTimeout
from nats.js import api
from nats.js.errors import BadRequestError, NotFoundError

from .codec import HDR_MSG_ID
from .topology import Topology, validate_filter, validate_publish
from .transport import ConsumerSpec, Delivery, PublishAck

log = logging.getLogger(__name__)


class NatsTransport:
    name = "nats"

    def __init__(self, nc, js):
        self._nc, self._js = nc, js

    @classmethod
    async def connect(cls, url: str, client_name: str = "apex-warm") -> "NatsTransport":
        nc = await nats.connect(url, name=client_name, connect_timeout=3, max_reconnect_attempts=-1)
        return cls(nc, nc.jetstream())

    async def ensure_topology(self, topology: Topology) -> None:
        topology.validate()
        for s in topology.streams:
            cfg = api.StreamConfig(
                name=s.name,
                subjects=list(s.subjects),
                retention=api.RetentionPolicy.LIMITS,
                discard=api.DiscardPolicy.OLD,
                max_age=float(s.max_age_secs),
                duplicate_window=float(s.duplicate_window_secs),
                storage=api.StorageType.FILE if s.storage == "file" else api.StorageType.MEMORY,
                max_bytes=s.max_bytes,
                max_msgs_per_subject=s.max_msgs_per_subject,
                num_replicas=s.replicas,
            )
            try:
                await self._js.add_stream(cfg)
            except BadRequestError:
                await self._js.update_stream(cfg)

    async def publish(self, subject: str, msg_id: str, headers: dict[str, str], payload: bytes) -> PublishAck:
        validate_publish(subject)
        hdrs = {k: v for k, v in headers.items() if k.lower() != HDR_MSG_ID.lower()}
        hdrs[HDR_MSG_ID] = msg_id
        ack = await self._js.publish(subject, payload, headers=hdrs)
        return PublishAck(ack.stream, ack.seq, bool(ack.duplicate))

    async def subscribe(self, spec: ConsumerSpec) -> "_NatsSubscription":
        for f in spec.filter_subjects:
            validate_filter(f)
        cfg = api.ConsumerConfig(
            durable_name=spec.durable,
            name=spec.durable,
            ack_policy=api.AckPolicy.EXPLICIT,
            ack_wait=float(spec.ack_wait),
            max_deliver=spec.max_deliver if spec.max_deliver is not None else -1,
            deliver_policy=api.DeliverPolicy.ALL if spec.deliver_policy == "all" else api.DeliverPolicy.NEW,
            max_ack_pending=spec.max_ack_pending,
            inactive_threshold=None if spec.durable else 30.0,
        )
        if len(spec.filter_subjects) == 1:
            cfg.filter_subject = spec.filter_subjects[0]
        elif spec.filter_subjects:
            cfg.filter_subjects = list(spec.filter_subjects)
        info = await self._js.add_consumer(spec.stream, cfg)
        psub = await self._js.pull_subscribe_bind(consumer=info.name, stream=spec.stream)
        return _NatsSubscription(psub, spec.batch)

    async def delete_stream(self, name: str) -> None:
        try:
            await self._js.delete_stream(name)
        except NotFoundError:
            pass

    async def close(self) -> None:
        await self._nc.drain()


class _NatsSubscription:
    """A background task fetches into a queue so a cancelled ``next()`` never loses
    an in-flight batch."""

    def __init__(self, psub, batch: int):
        self._psub = psub
        self._queue: asyncio.Queue[Delivery] = asyncio.Queue(maxsize=max(1, batch))
        self._batch = max(1, batch)
        self._task = asyncio.create_task(self._pump())

    async def _pump(self) -> None:
        while True:
            room = max(1, self._queue.maxsize - self._queue.qsize())
            try:
                msgs = await self._psub.fetch(min(room, self._batch), timeout=1.0)
            except NatsTimeout:
                continue
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - keep pulling; surface in logs
                log.warning("jetstream fetch failed: %s", exc)
                await asyncio.sleep(0.2)
                continue
            for m in msgs:
                await self._queue.put(self._delivery(m))

    @staticmethod
    def _delivery(m) -> Delivery:
        md = m.metadata
        return Delivery(
            subject=m.subject,
            headers=dict(m.headers or {}),
            payload=m.data,
            stream_sequence=md.sequence.stream,
            entry_id=str(md.sequence.stream),
            delivered=max(1, md.num_delivered),
            ack=m.ack,
            nak=lambda delay=None, _m=m: _m.nak(delay=delay),
            in_progress=m.in_progress,
            term=m.term,
        )

    async def next(self, timeout: float | None = None) -> Delivery | None:
        try:
            return await asyncio.wait_for(self._queue.get(), timeout)
        except TimeoutError:
            return None

    async def close(self) -> None:
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass
        try:
            await self._psub.unsubscribe()
        except Exception:  # noqa: BLE001
            pass
