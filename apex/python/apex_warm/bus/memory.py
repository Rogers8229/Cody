"""In-memory backend with JetStream semantics (tests and single-process runs)."""

from __future__ import annotations

import asyncio
import itertools
import time
from collections import OrderedDict
from dataclasses import dataclass, field

from .topology import Topology, matches, validate_filter, validate_publish
from .transport import ConsumerSpec, Delivery, PublishAck

DEFAULT_DUP_WINDOW = 120.0


@dataclass
class _Stored:
    subject: str
    headers: dict[str, str]
    payload: bytes
    at: float


@dataclass
class _Pending:
    deliveries: int
    deadline: float


@dataclass
class _Consumer:
    spec: ConsumerSpec
    cursor: int
    pending: dict[int, _Pending] = field(default_factory=dict)


class _Stream:
    def __init__(self, spec):
        self.spec = spec
        self.msgs: OrderedDict[int, _Stored] = OrderedDict()
        self.next_seq = 1
        self.dedup: OrderedDict[str, tuple[int, float]] = OrderedDict()
        self.consumers: dict[str, _Consumer] = {}

    def prune(self, now: float) -> None:
        if self.spec.max_age_secs > 0:
            while self.msgs:
                seq, m = next(iter(self.msgs.items()))
                if now - m.at < self.spec.max_age_secs:
                    break
                del self.msgs[seq]
        window = self.spec.duplicate_window_secs or DEFAULT_DUP_WINDOW
        while self.dedup:
            key, (_, at) = next(iter(self.dedup.items()))
            if now - at < window:
                break
            del self.dedup[key]


class MemoryTransport:
    name = "memory"

    def __init__(self) -> None:
        self._topology: Topology | None = None
        self._streams: dict[str, _Stream] = {}
        self._changed = asyncio.Condition()
        self._eph = itertools.count(1)

    async def ensure_topology(self, topology: Topology) -> None:
        topology.validate()
        for s in topology.streams:
            if s.name in self._streams:
                self._streams[s.name].spec = s
            else:
                self._streams[s.name] = _Stream(s)
        self._topology = topology

    async def publish(self, subject: str, msg_id: str, headers: dict[str, str], payload: bytes) -> PublishAck:
        validate_publish(subject)
        spec = self._topology.stream_for(subject) if self._topology else None
        if spec is None:
            raise LookupError(f"no stream captures {subject}")
        st = self._streams[spec.name]
        now = time.monotonic()
        st.prune(now)
        if msg_id in st.dedup:
            return PublishAck(spec.name, st.dedup[msg_id][0], True)
        seq = st.next_seq
        st.next_seq += 1
        st.msgs[seq] = _Stored(subject, dict(headers), payload, now)
        st.dedup[msg_id] = (seq, now)
        if spec.max_msgs_per_subject > 0:
            same = [s for s, m in st.msgs.items() if m.subject == subject]
            for s in same[: max(0, len(same) - spec.max_msgs_per_subject)]:
                del st.msgs[s]
        async with self._changed:
            self._changed.notify_all()
        return PublishAck(spec.name, seq, False)

    async def subscribe(self, spec: ConsumerSpec) -> "_MemorySubscription":
        for f in spec.filter_subjects:
            validate_filter(f)
        st = self._streams[spec.stream]
        name = spec.durable or f"_ephemeral_{next(self._eph)}"
        if name not in st.consumers:
            start = next(iter(st.msgs), st.next_seq) if spec.deliver_policy == "all" else st.next_seq
            st.consumers[name] = _Consumer(spec, start)
        else:
            st.consumers[name].spec = spec
        return _MemorySubscription(self, spec.stream, name, ephemeral=not spec.durable)

    async def delete_stream(self, name: str) -> None:
        self._streams.pop(name, None)

    async def close(self) -> None:
        pass

    async def _notify(self) -> None:
        async with self._changed:
            self._changed.notify_all()


class _MemorySubscription:
    def __init__(self, t: MemoryTransport, stream: str, consumer: str, ephemeral: bool):
        self._t, self._stream, self._consumer, self._ephemeral = t, stream, consumer, ephemeral

    def _step(self):
        st = self._t._streams.get(self._stream)
        if st is None or self._consumer not in st.consumers:
            return "closed", None
        now = time.monotonic()
        st.prune(now)
        c = st.consumers[self._consumer]
        for seq in sorted(s for s, p in c.pending.items() if p.deadline <= now):
            m = st.msgs.get(seq)
            if m is None:
                del c.pending[seq]
                continue
            p = c.pending[seq]
            if c.spec.max_deliver is not None and p.deliveries >= c.spec.max_deliver:
                del c.pending[seq]
                continue
            p.deliveries += 1
            p.deadline = now + c.spec.ack_wait
            return "deliver", self._delivery(seq, m, p.deliveries)
        if len(c.pending) < c.spec.max_ack_pending:
            for seq, m in st.msgs.items():
                if seq < c.cursor:
                    continue
                c.cursor = seq + 1
                if not c.spec.filter_subjects or any(matches(f, m.subject) for f in c.spec.filter_subjects):
                    c.pending[seq] = _Pending(1, now + c.spec.ack_wait)
                    return "deliver", self._delivery(seq, m, 1)
        deadlines = [p.deadline for p in c.pending.values()]
        return "wait", (min(deadlines) - now if deadlines else None)

    def _delivery(self, seq: int, m: _Stored, delivered: int) -> Delivery:
        t, stream, consumer = self._t, self._stream, self._consumer

        def pending() -> _Pending | None:
            st = t._streams.get(stream)
            c = st.consumers.get(consumer) if st else None
            return c.pending.get(seq) if c else None

        async def ack() -> None:
            st = t._streams.get(stream)
            if st and consumer in st.consumers:
                st.consumers[consumer].pending.pop(seq, None)
            await t._notify()

        async def nak(delay: float | None = None) -> None:
            if (p := pending()) is not None:
                p.deadline = time.monotonic() + (delay or 0)
            await t._notify()

        async def in_progress() -> None:
            st = t._streams.get(stream)
            if (p := pending()) is not None and st:
                p.deadline = time.monotonic() + st.consumers[consumer].spec.ack_wait

        return Delivery(m.subject, dict(m.headers), m.payload, seq, str(seq), delivered, ack, nak, in_progress, ack)

    async def next(self, timeout: float | None = None) -> Delivery | None:
        loop = asyncio.get_running_loop()
        end = None if timeout is None else loop.time() + timeout
        while True:
            async with self._t._changed:
                kind, value = self._step()
            if kind == "deliver":
                # Yield once per delivery: without it a consumer that always finds work
                # never suspends and starves the others in its group.
                await asyncio.sleep(0)
                return value
            async with self._t._changed:
                kind, value = self._step()
                if kind == "deliver":
                    return value
                if kind == "closed":
                    return None
                wait = value
                if end is not None:
                    remaining = end - loop.time()
                    if remaining <= 0:
                        return None
                    wait = remaining if wait is None else min(wait, remaining)
                try:
                    await asyncio.wait_for(self._t._changed.wait(), timeout=wait)
                except TimeoutError:
                    pass

    async def close(self) -> None:
        if self._ephemeral:
            st = self._t._streams.get(self._stream)
            if st:
                st.consumers.pop(self._consumer, None)
