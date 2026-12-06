"""Envelope and payload types, mirroring ``apex-core`` field for field.

Wire rules shared with Rust:

* field names are snake_case and travel by name (MessagePack maps);
* enums travel as lowercase strings (``"solana"``, ``"pumpfun"``, ``"launch"``);
* token amounts travel as decimal strings (MessagePack has no 128-bit integers);
* ``None`` travels as nil.
"""

from __future__ import annotations

import hashlib
import os
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, ClassVar

SCHEMA_VERSION = 1
MAX_HOPS = 16
MAX_KEY_LEN = 160
_KEY_ALLOWED = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-:/")


def unix_nanos() -> int:
    return time.time_ns()


def idempotency_key(*parts: str) -> str:
    """Same normalisation as ``IdempotencyKey::from_parts`` in Rust."""
    raw = ":".join("".join(c if c in _KEY_ALLOWED else "_" for c in p) for p in parts)
    if raw and len(raw) <= MAX_KEY_LEN:
        return raw
    return "h:" + hashlib.sha256(raw.encode()).hexdigest()


def new_message_id() -> str:
    """UUIDv7: time-ordered, unique per message copy."""
    ms = time.time_ns() // 1_000_000
    rand = int.from_bytes(os.urandom(10), "big")
    value = (ms & ((1 << 48) - 1)) << 80 | 0x7 << 76 | (rand >> 66 & 0xFFF) << 64 | 0b10 << 62 | rand & ((1 << 62) - 1)
    return str(uuid.UUID(int=value))


def _random_hex(nbytes: int) -> str:
    while True:
        h = os.urandom(nbytes).hex()
        if any(c != "0" for c in h):
            return h


@dataclass(frozen=True, slots=True)
class TraceContext:
    trace_id: str
    span_id: str
    sampled: bool = True

    @classmethod
    def new_root(cls) -> "TraceContext":
        return cls(_random_hex(16), _random_hex(8))

    def child(self) -> "TraceContext":
        return TraceContext(self.trace_id, _random_hex(8), self.sampled)

    def to_traceparent(self) -> str:
        return f"00-{self.trace_id}-{self.span_id}-{'01' if self.sampled else '00'}"

    def to_wire(self) -> dict:
        return {"trace_id": self.trace_id, "span_id": self.span_id, "sampled": self.sampled}

    @classmethod
    def from_wire(cls, d: dict) -> "TraceContext":
        return cls(d["trace_id"], d["span_id"], d.get("sampled", True))


@dataclass(frozen=True, slots=True)
class Hop:
    agent: str
    at_ns: int

    def to_wire(self) -> dict:
        return {"agent": self.agent, "at_ns": self.at_ns}


def _amount(v: Any) -> int:
    if isinstance(v, bool):
        raise TypeError("amount cannot be a bool")
    if isinstance(v, int):
        if v < 0:
            raise ValueError("negative amount")
        return v
    if isinstance(v, str) and v.isdigit():
        return int(v)
    raise ValueError(f"invalid amount {v!r}")


@dataclass(slots=True)
class TokenMeta:
    name: str | None = None
    symbol: str | None = None
    uri: str | None = None
    token_program: str | None = None
    decimals: int | None = None
    flags: list[str] = field(default_factory=list)

    def to_wire(self) -> dict:
        return {"name": self.name, "symbol": self.symbol, "uri": self.uri, "token_program": self.token_program,
                "decimals": self.decimals, "flags": list(self.flags)}

    @classmethod
    def from_wire(cls, d: dict) -> "TokenMeta":
        return cls(d.get("name"), d.get("symbol"), d.get("uri"), d.get("token_program"), d.get("decimals"), list(d.get("flags") or []))


@dataclass(slots=True)
class LiquiditySnapshot:
    token_reserve: int
    quote_reserve: int
    quote_token: str
    is_virtual: bool

    def to_wire(self) -> dict:
        return {"token_reserve": str(self.token_reserve), "quote_reserve": str(self.quote_reserve),
                "quote_token": self.quote_token, "is_virtual": self.is_virtual}

    @classmethod
    def from_wire(cls, d: dict) -> "LiquiditySnapshot":
        return cls(_amount(d["token_reserve"]), _amount(d["quote_reserve"]), d["quote_token"], bool(d["is_virtual"]))


@dataclass(slots=True)
class TokenSignal:
    """``apex_core::signal::TokenSignal``."""

    KIND: ClassVar[str] = "token_signal"
    chain: str
    kind: str
    venue: str
    token: str
    pool: str | None
    age_ms: int
    source: str
    tx: str
    slot: int
    commitment: str
    observed_at_ns: int
    block_time_s: int | None = None
    creator: str | None = None
    meta: TokenMeta | None = None
    liquidity: LiquiditySnapshot | None = None

    def idempotency_key(self) -> str:
        subject = self.pool or self.token if self.kind == "pool_created" else self.token
        return idempotency_key(self.chain, self.venue, self.kind, subject)

    def to_wire(self) -> dict:
        return {
            "chain": self.chain, "kind": self.kind, "venue": self.venue, "token": self.token, "pool": self.pool,
            "age_ms": self.age_ms, "source": self.source, "tx": self.tx, "slot": self.slot, "commitment": self.commitment,
            "observed_at_ns": self.observed_at_ns, "block_time_s": self.block_time_s, "creator": self.creator,
            "meta": self.meta.to_wire() if self.meta else None,
            "liquidity": self.liquidity.to_wire() if self.liquidity else None,
        }

    @classmethod
    def from_wire(cls, d: dict) -> "TokenSignal":
        return cls(
            chain=d["chain"], kind=d["kind"], venue=d["venue"], token=d["token"], pool=d.get("pool"),
            age_ms=int(d["age_ms"]), source=d["source"], tx=d["tx"], slot=int(d["slot"]), commitment=d["commitment"],
            observed_at_ns=int(d["observed_at_ns"]), block_time_s=d.get("block_time_s"), creator=d.get("creator"),
            meta=TokenMeta.from_wire(d["meta"]) if d.get("meta") else None,
            liquidity=LiquiditySnapshot.from_wire(d["liquidity"]) if d.get("liquidity") else None,
        )


#: Payload classes by ``kind``. Unknown kinds decode to plain dicts.
PAYLOADS: dict[str, Any] = {TokenSignal.KIND: TokenSignal}


@dataclass(slots=True)
class Envelope:
    """``apex_core::envelope::Envelope``."""

    key: str
    kind: str
    producer: str
    payload: Any
    id: str = field(default_factory=new_message_id)
    produced_ns: int = field(default_factory=unix_nanos)
    trace: TraceContext = field(default_factory=TraceContext.new_root)
    hops: list[Hop] = field(default_factory=list)
    v: int = SCHEMA_VERSION

    @classmethod
    def new(cls, producer: str, key: str, payload: Any, kind: str | None = None) -> "Envelope":
        kind = kind or getattr(payload, "KIND", None)
        if not kind:
            raise ValueError("kind is required for payloads without a KIND")
        now = unix_nanos()
        return cls(key=key, kind=kind, producer=producer, payload=payload, produced_ns=now, hops=[Hop(producer, now)])

    def caused(self, producer: str, key: str, payload: Any, kind: str | None = None) -> "Envelope":
        """A new envelope continuing this one's trace (``Envelope::caused_by``)."""
        child = Envelope.new(producer, key, payload, kind)
        hops = [*self.hops, child.hops[0]]
        if len(hops) > MAX_HOPS:
            hops = [hops[0], *hops[len(hops) - (MAX_HOPS - 1):]]
        child.hops = hops
        child.trace = self.trace.child()
        return child

    def age_ns(self) -> int:
        return max(0, unix_nanos() - self.produced_ns)

    def to_wire(self) -> dict:
        payload = self.payload.to_wire() if hasattr(self.payload, "to_wire") else self.payload
        return {
            "v": self.v, "id": self.id, "key": self.key, "kind": self.kind, "producer": self.producer,
            "produced_ns": self.produced_ns, "trace": self.trace.to_wire(),
            "hops": [h.to_wire() for h in self.hops], "payload": payload,
        }

    @classmethod
    def from_wire(cls, d: dict) -> "Envelope":
        kind = d["kind"]
        payload_cls = PAYLOADS.get(kind)
        payload = payload_cls.from_wire(d["payload"]) if payload_cls else d["payload"]
        return cls(
            key=d["key"], kind=kind, producer=d["producer"], payload=payload, id=d["id"],
            produced_ns=int(d["produced_ns"]), trace=TraceContext.from_wire(d["trace"]),
            hops=[Hop(h["agent"], int(h["at_ns"])) for h in d.get("hops") or []], v=int(d["v"]),
        )
