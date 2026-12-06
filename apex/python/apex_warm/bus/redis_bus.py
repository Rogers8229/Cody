"""Redis Streams backend (mirror of ``apex_bus::redis_streams``: same keys, same Lua
publish script, same entry fields, same consumer-group start rules), so Rust and
Python agents interoperate on one Redis."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from importlib import resources

import redis.asyncio as aioredis
from redis.exceptions import ResponseError

from .codec import HDR_MSG_ID
from .topology import StreamSpec, Topology, matches, validate_filter, validate_publish
from .transport import ConsumerSpec, Delivery, PublishAck

log = logging.getLogger(__name__)

PUBLISH_LUA = resources.files(__package__).joinpath("redis_publish.lua").read_text()
DEFAULT_DUP_WINDOW_MS = 120_000
REGISTRY_REFRESH = 1.0
RECLAIM_BATCH = 64


def _s(v) -> str:
    return v.decode() if isinstance(v, bytes) else str(v)


class RedisTransport:
    name = "redis"

    def __init__(self, client: aioredis.Redis, prefix: str):
        self._r = client
        self._prefix = "{" + prefix + "}"
        self._topology: Topology | None = None
        self._publish = client.register_script(PUBLISH_LUA)

    @classmethod
    async def connect(cls, url: str, prefix: str = "apex") -> "RedisTransport":
        client = aioredis.from_url(url, decode_responses=False)
        await client.ping()
        return cls(client, prefix)

    def stream_key(self, subject: str) -> str:
        return f"{self._prefix}:st:{subject}"

    def dedup_key(self, stream: str, msg_id: str) -> str:
        return f"{self._prefix}:dd:{stream}:{msg_id}"

    def registry_key(self, stream: str) -> str:
        return f"{self._prefix}:subj:{stream}"

    @staticmethod
    def trim_rule(spec: StreamSpec) -> str:
        if spec.max_msgs_per_subject > 0:
            return f"MAXLEN:=:{spec.max_msgs_per_subject}"
        if spec.max_age_secs > 0:
            return f"MINID:~:{max(0, time.time_ns() // 1_000_000 - spec.max_age_secs * 1000)}"
        return "0"

    async def ensure_topology(self, topology: Topology) -> None:
        topology.validate()
        await self._r.ping()
        self._topology = topology

    async def publish(self, subject: str, msg_id: str, headers: dict[str, str], payload: bytes) -> PublishAck:
        validate_publish(subject)
        spec = self._topology.stream_for(subject) if self._topology else None
        if spec is None:
            raise LookupError(f"no stream captures {subject}")
        dedup_ms = spec.duplicate_window_secs * 1000 if spec.duplicate_window_secs else DEFAULT_DUP_WINDOW_MS
        pairs = [[k, v] for k, v in headers.items() if k.lower() != HDR_MSG_ID.lower()] + [[HDR_MSG_ID, msg_id]]
        entry_id, dup = await self._publish(
            keys=[self.stream_key(subject), self.dedup_key(spec.name, msg_id), self.registry_key(spec.name)],
            args=[dedup_ms, self.trim_rule(spec), subject, "s", subject, "p", payload, "h",
                  json.dumps(pairs, separators=(",", ":"))],
        )
        entry_id = _s(entry_id)
        return PublishAck(spec.name, int(entry_id.split("-")[0]), int(dup) == 1)

    async def subjects_of(self, stream: str) -> list[str]:
        return [_s(m) for m in await self._r.smembers(self.registry_key(stream))]

    async def subscribe(self, spec: ConsumerSpec) -> "_RedisSubscription":
        stream = self._topology.stream(spec.stream) if self._topology else None
        if stream is None:
            raise LookupError(f"stream {spec.stream} does not exist")
        for f in spec.filter_subjects:
            validate_filter(f)
        sub = _RedisSubscription(self, stream, spec)
        await sub.start()
        return sub

    async def delete_stream(self, name: str) -> None:
        keys = [self.stream_key(s) for s in await self.subjects_of(name)] + [self.registry_key(name)]
        await self._r.delete(*keys)

    async def close(self) -> None:
        await self._r.aclose()


class _RedisSubscription:
    """Reads in a background task into a bounded queue (cancel-safe ``next()``)."""

    def __init__(self, t: RedisTransport, stream: StreamSpec, spec: ConsumerSpec):
        self._t, self._r = t, t._r
        self._stream = stream
        self._spec = spec
        self._filters = list(spec.filter_subjects) or list(stream.subjects)
        self._ephemeral = not spec.durable
        self._group = spec.durable or f"_eph_{int.from_bytes(__import__('os').urandom(8), 'big'):016x}"
        self._consumer = spec.instance
        self._ack_wait_ms = max(1, int(spec.ack_wait * 1000))
        # New: existing subjects start at "$", later-discovered ones at "0" (see Rust).
        self._start_id = "0" if spec.deliver_policy == "all" else "$"
        self._batch = max(1, min(spec.batch, spec.max_ack_pending))
        self._queue: asyncio.Queue[Delivery] = asyncio.Queue(maxsize=self._batch)
        self._keys: list[str] = []
        self._known: set[str] = set()
        self._outstanding: dict[str, float] = {}
        self._last_refresh = 0.0
        self._last_reclaim = time.monotonic()
        self._reclaim_every = min(1.0, max(0.05, spec.ack_wait / 4))
        self._task: asyncio.Task | None = None

    async def start(self) -> None:
        await self._refresh()
        self._start_id = "0"
        self._task = asyncio.create_task(self._run())

    async def _refresh(self) -> None:
        self._last_refresh = time.monotonic()
        subjects = await self._t.subjects_of(self._stream.name)
        subjects += [f for f in self._filters if "*" not in f and not f.endswith(">")]
        for subj in subjects:
            if subj in self._known or not any(matches(f, subj) for f in self._filters):
                continue
            key = self._t.stream_key(subj)
            try:
                await self._r.xgroup_create(key, self._group, id=self._start_id, mkstream=True)
            except ResponseError as exc:
                if "BUSYGROUP" not in str(exc):
                    raise
            self._known.add(subj)
            self._keys.append(key)

    def _delivery(self, key: str, entry_id: str, fields: dict, delivered: int) -> Delivery:
        f = {_s(k): v for k, v in fields.items()}
        headers = dict(json.loads(f["h"])) if f.get("h") else {}
        self._outstanding[entry_id] = time.monotonic()
        r, group, consumer, ack_wait_ms = self._r, self._group, self._consumer, self._ack_wait_ms

        async def ack() -> None:
            await r.xack(key, group, entry_id)
            self._outstanding.pop(entry_id, None)

        async def nak(delay: float | None = None) -> None:
            idle = max(0, ack_wait_ms - int((delay or 0) * 1000))
            await r.xclaim(key, group, consumer, min_idle_time=0, message_ids=[entry_id], idle=idle, justid=True)
            self._outstanding.pop(entry_id, None)

        async def in_progress() -> None:
            await r.xclaim(key, group, consumer, min_idle_time=0, message_ids=[entry_id], justid=True)

        return Delivery(_s(f.get("s", b"")), headers, f.get("p", b""), int(entry_id.split("-")[0]), entry_id,
                        delivered, ack, nak, in_progress, ack)

    async def _reclaim(self) -> None:
        self._last_reclaim = time.monotonic()
        for key in list(self._keys):
            res = await self._r.xautoclaim(key, self._group, self._consumer, min_idle_time=self._ack_wait_ms,
                                           start_id="0-0", count=RECLAIM_BATCH)
            entries = res[1] if len(res) > 1 else []
            for entry_id, fields in entries:
                entry_id = _s(entry_id)
                if not fields:
                    await self._r.xack(key, self._group, entry_id)
                    continue
                rows = await self._r.xpending_range(key, self._group, min=entry_id, max=entry_id, count=1)
                count = max(1, int(rows[0]["times_delivered"])) if rows else 1
                if self._spec.max_deliver is not None and count > self._spec.max_deliver:
                    await self._r.xack(key, self._group, entry_id)
                    continue
                await self._queue.put(self._delivery(key, entry_id, fields, count))

    async def _read(self) -> None:
        now = time.monotonic()
        horizon = self._spec.ack_wait
        for eid in [e for e, at in self._outstanding.items() if now - at > horizon]:
            del self._outstanding[eid]  # reclaimable by anyone now; no longer ours
        room = self._queue.maxsize - self._queue.qsize()
        budget = min(room, self._spec.max_ack_pending - len(self._outstanding), self._batch)
        if budget <= 0:
            await asyncio.sleep(0.005)
            return
        if not self._keys:
            await asyncio.sleep(0.2)
            return
        try:
            res = await self._r.xreadgroup(self._group, self._consumer, {k: ">" for k in self._keys}, count=budget, block=200)
        except ResponseError as exc:
            if "NOGROUP" in str(exc):
                self._keys.clear()
                self._known.clear()
                await self._refresh()
                return
            raise
        # RESP2 reply (the client never negotiates RESP3): [[key, [(id, {field: value}), ...]], ...]
        for key, entries in res or []:
            for entry_id, fields in entries:
                if fields:
                    await self._queue.put(self._delivery(_s(key), _s(entry_id), fields, 1))

    async def _run(self) -> None:
        while True:
            try:
                if time.monotonic() - self._last_refresh >= REGISTRY_REFRESH:
                    await self._refresh()
                if time.monotonic() - self._last_reclaim >= self._reclaim_every:
                    await self._reclaim()
                await self._read()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - transient errors: log and keep reading
                log.warning("redis subscription error: %s", exc)
                await asyncio.sleep(0.1)

    async def next(self, timeout: float | None = None) -> Delivery | None:
        try:
            return await asyncio.wait_for(self._queue.get(), timeout)
        except TimeoutError:
            return None

    async def close(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        if self._ephemeral:
            for key in self._keys:
                try:
                    await self._r.xgroup_destroy(key, self._group)
                except ResponseError:
                    pass
