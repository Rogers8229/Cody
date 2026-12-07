"""The Rust conformance suite's core cases, run against the Python transports.

Memory always runs; NATS and Redis run when APEX_TEST_NATS_URL / APEX_TEST_REDIS_URL
are set (same servers as the Rust suite)."""

import asyncio
import os
import time

import pytest

from apex_warm.bus import Bus, ConsumerSpec, Envelope, Topology
from apex_warm.bus.codec import HDR_CONTENT_TYPE, HDR_DLQ_REASON, HDR_KIND, MSGPACK, header
from apex_warm.bus.memory import MemoryTransport

from conftest import CONFIGS, NATS_URL, REDIS_URL

SUBJECT = "apex.signal.test.ping"
KIND = "test_ping"


def _topology(ns: str) -> Topology:
    base = Topology.load(CONFIGS / "bus" / "topology.toml")
    from dataclasses import replace
    keep = [replace(s, max_bytes=16 * 1024 * 1024) for s in base.streams if s.name in ("APEX_SIGNALS", "APEX_DLQ")]
    return Topology(tuple(keep)).namespaced(ns)


async def _transport(kind: str):
    if kind == "memory":
        return MemoryTransport()
    if kind == "nats":
        from apex_warm.bus.nats_bus import NatsTransport
        return await NatsTransport.connect(NATS_URL, "apex-warm-tests")
    from apex_warm.bus.redis_bus import RedisTransport
    return await RedisTransport.connect(REDIS_URL, f"pytest{os.urandom(4).hex()}")


BACKENDS = ["memory"] + (["nats"] if NATS_URL else []) + (["redis"] if REDIS_URL else [])


@pytest.fixture(params=BACKENDS)
async def bus(request):
    ns = f"p{os.urandom(6).hex()}"
    b = Bus(await _transport(request.param), _topology(ns), namespace=ns)
    await b.ensure_topology()
    yield b
    for s in b.topology.streams:
        await b.transport.delete_stream(s.name)
    await b.close()


def ping(n: int, text: str | None = None) -> Envelope:
    return Envelope.new("py-conformance", f"ping:{n}", {"n": n, "text": text or f"message {n}"}, kind=KIND)


def spec(bus: Bus, durable: str, **kw) -> ConsumerSpec:
    return ConsumerSpec(stream=bus.stream("APEX_SIGNALS"), durable=durable, filter_subjects=[bus.subject(SUBJECT)],
                        ack_wait=kw.pop("ack_wait", 1.0), instance=kw.pop("instance", "i1"), **kw)


async def test_roundtrip(bus):
    sub = await bus.subscribe(spec(bus, "rt"), kind=KIND)
    sent = ping(1)
    ack = await bus.publish(bus.subject(SUBJECT), sent)
    assert not ack.duplicate and ack.stream == bus.stream("APEX_SIGNALS")
    r = await sub.next(timeout=5)
    assert r is not None and r.envelope == sent and r.delivered == 1
    await r.ack()
    await sub.close()


async def test_publisher_dedup(bus):
    sub = await bus.subscribe(spec(bus, "dd"), kind=KIND)
    assert not (await bus.publish(bus.subject(SUBJECT), ping(7))).duplicate
    assert (await bus.publish(bus.subject(SUBJECT), ping(7, "a later copy"))).duplicate
    r = await sub.next(timeout=5)
    assert r.envelope.payload["text"] == "message 7"
    await r.ack()
    assert await sub.next(timeout=1.5) is None
    await sub.close()


async def test_redelivery_after_ack_wait(bus):
    sub = await bus.subscribe(spec(bus, "rd"), kind=KIND)
    await bus.publish(bus.subject(SUBJECT), ping(2))
    first = await sub.next(timeout=5)
    t = time.monotonic()
    again = await sub.next(timeout=6)
    assert again is not None and again.delivered == 2 and time.monotonic() - t >= 0.8
    await again.ack()
    assert await sub.next(timeout=2.5) is None
    await sub.close()


async def test_nak_with_delay(bus):
    sub = await bus.subscribe(spec(bus, "nk", ack_wait=5.0), kind=KIND)
    await bus.publish(bus.subject(SUBJECT), ping(3))
    first = await sub.next(timeout=5)
    t = time.monotonic()
    await first.nak(0.3)
    again = await sub.next(timeout=4)
    waited = time.monotonic() - t
    assert again is not None and again.delivered == 2 and 0.25 <= waited < 4.0
    await again.ack()
    await sub.close()


async def test_max_deliver(bus):
    sub = await bus.subscribe(spec(bus, "md", max_deliver=2), kind=KIND)
    await bus.publish(bus.subject(SUBJECT), ping(4))
    a = await sub.next(timeout=5)
    b = await sub.next(timeout=6)
    assert (a.delivered, b.delivered) == (1, 2)
    assert await sub.next(timeout=3) is None
    await sub.close()


async def test_crash_and_resume(bus):
    await bus.publish(bus.subject(SUBJECT), ping(6))
    sub = await bus.subscribe(spec(bus, "cr"), kind=KIND)
    assert (await sub.next(timeout=5)).delivered == 1
    await sub.close()  # "crash": never acked
    sub = await bus.subscribe(spec(bus, "cr"), kind=KIND)
    r = await sub.next(timeout=8)
    assert r is not None and r.envelope.payload["n"] == 6 and r.delivered == 2
    await r.ack()
    await sub.close()


async def test_deliver_new_only(bus):
    await bus.publish(bus.subject(SUBJECT), ping(8))
    await asyncio.sleep(0.02)
    sub = await bus.subscribe(spec(bus, "dn", deliver_policy="new"), kind=KIND)
    await bus.publish(bus.subject(SUBJECT), ping(9))
    r = await sub.next(timeout=5)
    assert r is not None and r.envelope.payload["n"] == 9
    await r.ack()
    assert await sub.next(timeout=1.0) is None
    await sub.close()


async def test_competing_consumers(bus):
    a = await bus.subscribe(spec(bus, "cc", instance="a", batch=1), kind=KIND)
    b = await bus.subscribe(spec(bus, "cc", instance="b", batch=1), kind=KIND)
    for n in range(30):
        await bus.publish(bus.subject(SUBJECT), ping(100 + n))
    seen, counts = set(), {"a": 0, "b": 0}

    async def drain(name, sub):
        while len(seen) < 30:
            r = await sub.next(timeout=0.5)
            if r is None:
                continue
            assert r.envelope.payload["n"] not in seen, "duplicate delivery"
            seen.add(r.envelope.payload["n"])
            counts[name] += 1
            await r.ack()

    await asyncio.wait_for(asyncio.gather(drain("a", a), drain("b", b)), timeout=20)
    assert len(seen) == 30 and counts["a"] > 0 and counts["b"] > 0, counts
    await a.close()
    await b.close()


async def test_poison_goes_to_dlq(bus):
    sub = await bus.subscribe(spec(bus, "ps"), kind=KIND)
    dlq_subject = bus.dlq_subject(bus.subject(SUBJECT))
    dlq = await bus.transport.subscribe(ConsumerSpec(stream=bus.stream("APEX_DLQ"), durable="dlq",
                                                     filter_subjects=[dlq_subject], instance="i1"))
    await bus.publish_bytes(bus.subject(SUBJECT), "poison-1", {HDR_CONTENT_TYPE: MSGPACK, HDR_KIND: KIND}, b"\xc1not msgpack")
    await bus.publish(bus.subject(SUBJECT), ping(10))
    r = await sub.next(timeout=5)
    assert r.envelope.payload["n"] == 10
    await r.ack()
    d = await dlq.next(timeout=5)
    assert d is not None and d.subject == dlq_subject and d.payload == b"\xc1not msgpack"
    assert "decode" in header(d.headers, HDR_DLQ_REASON)
    await d.ack()
    await dlq.close()
    await sub.close()


async def test_cancelled_receives_lose_nothing(bus):
    sub = await bus.subscribe(spec(bus, "cx", ack_wait=30.0), kind=KIND)

    async def publish():
        for n in range(30):
            await bus.publish(bus.subject(SUBJECT), ping(500 + n))
            await asyncio.sleep(0.003)

    task = asyncio.create_task(publish())
    got, deadline = [], time.monotonic() + 10
    while len(got) < 30 and time.monotonic() < deadline:
        try:
            r = await asyncio.wait_for(sub.next(), timeout=0.0005)
        except TimeoutError:
            continue
        if r is not None:
            assert r.delivered == 1, f"message {r.envelope.payload['n']} was stranded"
            got.append(r.envelope.payload["n"])
            await r.ack()
    await task
    assert got == list(range(500, 530))
    await sub.close()
