"""Tail token signals from the bus and report latency from ingestion to here.

    python -m apex_warm.tools.tail --config ../configs/apex.toml --secs 60

``ingest->here`` is measured from the hot path's receipt of the WebSocket notification
(``observed_at_ns``) to this process decoding the envelope: the full Rust -> bus ->
Python path, on one host's clock.
"""

from __future__ import annotations

import argparse
import asyncio
import collections
import json
import sys
import time

from apex_warm.bus import BusConfig, ConsumerSpec, TokenSignal, connect


async def run(args) -> int:
    cfg = BusConfig.from_toml(args.config)
    cfg.client_name = "apex-tail"
    bus = await connect(cfg)
    spec = ConsumerSpec(stream=bus.stream("APEX_SIGNALS"), durable=None, filter_subjects=[bus.subject(args.subject)],
                        deliver_policy="new", ack_wait=10.0)
    sub = await bus.subscribe(spec, kind=TokenSignal.KIND)
    lat_ms, kinds = [], collections.Counter()
    end = time.monotonic() + args.secs
    while time.monotonic() < end:
        r = await sub.next(timeout=max(0.1, end - time.monotonic()))
        if r is None:
            continue
        s: TokenSignal = r.envelope.payload
        lat_ms.append((time.time_ns() - s.observed_at_ns) / 1e6)
        kinds[f"{s.venue}:{s.kind}"] += 1
        if args.print:
            name = s.meta.name if s.meta else None
            print(json.dumps({"kind": s.kind, "venue": s.venue, "token": s.token, "name": name, "age_ms": s.age_ms,
                              "ingest_to_here_ms": round(lat_ms[-1], 2)}))
        await r.ack()
    await sub.close()
    await bus.close()
    lat_ms.sort()
    pick = lambda q: round(lat_ms[round((len(lat_ms) - 1) * q)], 2) if lat_ms else None  # noqa: E731
    print(json.dumps({"signals": len(lat_ms), "by_kind": dict(kinds),
                      "ingest_to_here_ms": {"p50": pick(0.5), "p99": pick(0.99), "max": pick(1.0)}}), file=sys.stderr)
    return 0 if lat_ms else 1


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default="configs/apex.toml")
    ap.add_argument("--subject", default="apex.signal.token.solana")
    ap.add_argument("--secs", type=float, default=60)
    ap.add_argument("--print", action="store_true", help="print each signal")
    args = ap.parse_args()
    try:
        import uvloop
        uvloop.install()
    except ImportError:
        pass
    return asyncio.run(run(args))


if __name__ == "__main__":
    sys.exit(main())
