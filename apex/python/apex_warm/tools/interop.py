"""Live Rust <-> Python bus interop helper, driven by ``apex-bus/tests/interop.rs``.

    python -m apex_warm.tools.interop publish --backend nats --url nats://127.0.0.1:4222 --namespace ns1 --count 20
    python -m apex_warm.tools.interop consume --backend redis --url redis://127.0.0.1:6379 --namespace ns1 \
        --prefix p1 --count 20 --expect-producer rust-interop

Exit status 0 means every message arrived, decoded as a TokenSignal, and came from
the expected producer.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time

from apex_warm.bus import BusConfig, ConsumerSpec, Envelope, LiquiditySnapshot, TokenMeta, TokenSignal, connect

SOL = "So11111111111111111111111111111111111111112"


def make_signal(i: int, producer: str) -> TokenSignal:
    return TokenSignal(
        chain="solana", kind="launch", venue="pumpfun", token=f"InteropToken{i:04d}", pool=f"InteropPool{i:04d}",
        age_ms=i, source=producer, tx=f"interop-sig-{i}", slot=1_000 + i, commitment="processed",
        observed_at_ns=time.time_ns(), block_time_s=1_796_583_119, creator=None,
        meta=TokenMeta(name=f"Interop {i}", symbol="INTR", token_program="TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb",
                       decimals=6, flags=["token_2022"]),
        liquidity=LiquiditySnapshot(1_073_000_000_000_000 + i, 30_000_000_000, SOL, True),
    )


async def run(args) -> int:
    cfg = BusConfig(backend=args.backend, namespace=args.namespace, redis_prefix=args.prefix, client_name="py-interop")
    if args.backend == "nats":
        cfg.nats_url = args.url
    else:
        cfg.redis_url = args.url
    bus = await connect(cfg)
    subject = bus.subject("apex.signal.token.solana")
    try:
        if args.cmd == "publish":
            for i in range(args.count):
                sig = make_signal(i, "python-interop")
                await bus.publish(subject, Envelope.new("python-interop", sig.idempotency_key(), sig))
            print(json.dumps({"published": args.count}))
            return 0
        spec = ConsumerSpec(stream=bus.stream("APEX_SIGNALS"), durable="py-interop", filter_subjects=[subject],
                            ack_wait=10.0, instance="py")
        sub = await bus.subscribe(spec, kind=TokenSignal.KIND)
        got: list[str] = []
        deadline = time.monotonic() + args.timeout
        while len(got) < args.count and time.monotonic() < deadline:
            r = await sub.next(timeout=max(0.1, deadline - time.monotonic()))
            if r is None:
                continue
            p = r.envelope.payload
            if not isinstance(p, TokenSignal) or r.envelope.producer != args.expect_producer:
                print(json.dumps({"error": "unexpected message", "producer": r.envelope.producer}), file=sys.stderr)
                return 2
            if p.liquidity.token_reserve < 1_073_000_000_000_000 or p.meta.decimals != 6:
                print(json.dumps({"error": "payload mismatch", "token": p.token}), file=sys.stderr)
                return 3
            got.append(p.token)
            await r.ack()
        await sub.close()
        print(json.dumps({"received": len(got), "first": got[:2]}))
        return 0 if len(got) == args.count else 1
    finally:
        await bus.close()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["publish", "consume"])
    ap.add_argument("--backend", choices=["nats", "redis"], required=True)
    ap.add_argument("--url", required=True)
    ap.add_argument("--namespace", required=True)
    ap.add_argument("--prefix", default="apex")
    ap.add_argument("--count", type=int, default=20)
    ap.add_argument("--timeout", type=float, default=20.0)
    ap.add_argument("--expect-producer", default="rust-interop")
    args = ap.parse_args()
    try:
        import uvloop
        uvloop.install()
    except ImportError:
        pass
    return asyncio.run(run(args))


if __name__ == "__main__":
    sys.exit(main())
