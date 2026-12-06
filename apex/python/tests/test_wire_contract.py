"""The wire format agreed with Rust (see apex-bus/tests/golden.rs)."""

import json

import msgpack

from apex_warm.bus import Envelope, TokenSignal, idempotency_key
from apex_warm.bus.codec import decode, encode
from apex_warm.bus.redis_bus import PUBLISH_LUA
from apex_warm.bus.topology import Topology, matches, overlaps

from conftest import CONFIGS, FIXTURES


def test_decodes_rust_msgpack_and_json_identically():
    from_msgpack = Envelope.from_wire(decode((FIXTURES / "token_signal.rust.msgpack").read_bytes()))
    from_json = Envelope.from_wire(json.loads((FIXTURES / "token_signal.rust.json").read_text()))
    assert from_msgpack == from_json
    env = from_msgpack
    assert isinstance(env.payload, TokenSignal)
    p = env.payload
    assert (p.chain, p.kind, p.venue, p.commitment) == ("solana", "launch", "pumpfun", "processed")
    assert p.liquidity.token_reserve == 1_073_000_000_000_000 and isinstance(p.liquidity.token_reserve, int)
    assert p.meta.name == "Hashgate" and p.meta.decimals == 6 and p.meta.flags == ["token_2022"]
    assert env.trace.to_traceparent() == "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
    assert env.key == p.idempotency_key() == idempotency_key("solana", "pumpfun", "launch", p.token)


def test_python_encoding_is_byte_identical_to_rust_and_feeds_the_rust_test():
    rust_bytes = (FIXTURES / "token_signal.rust.msgpack").read_bytes()
    env = Envelope.from_wire(decode(rust_bytes))
    py_bytes = encode(env.to_wire())
    # Same field order, minimal integer encodings, str8 strings: byte-identical.
    assert py_bytes == rust_bytes
    # Rust's golden test decodes this file.
    (FIXTURES / "token_signal.python.msgpack").write_bytes(py_bytes)
    assert Envelope.from_wire(msgpack.unpackb(py_bytes)) == env


def test_rust_json_wire_dict_roundtrips_exactly():
    wire = json.loads((FIXTURES / "token_signal.rust.json").read_text())
    assert Envelope.from_wire(wire).to_wire() == wire


def test_idempotency_keys_match_rust_rules():
    assert idempotency_key("solana", "pumpfun", "launch", "Mint1111") == "solana:pumpfun:launch:Mint1111"
    assert idempotency_key("a b\nc") == "a_b_c"
    long = "x" * 161
    k = idempotency_key(long)
    assert k.startswith("h:") and k == idempotency_key(long) and len(k) <= 160


def test_lua_script_is_the_shared_copy():
    assert PUBLISH_LUA == (CONFIGS / "bus" / "redis_publish.lua").read_text()


def test_topology_and_subject_rules_match_rust():
    t = Topology.load(CONFIGS / "bus" / "topology.toml")
    assert t.stream_for("apex.signal.token.solana").name == "APEX_SIGNALS"
    assert t.stream_for("apex.order.intent.solana").name == "APEX_ORDERS"
    assert t.stream_for("apex.dlq.apex.signal.token.solana").name == "APEX_DLQ"
    assert t.stream_for("nope.x") is None
    ns = t.namespaced("t42")
    assert ns.stream_for("t42.apex.signal.token.solana").name == "T42_APEX_SIGNALS"
    # the same cases as apex_bus::subject tests
    assert matches("apex.signal.>", "apex.signal.token.solana")
    assert not matches("apex.signal.>", "apex.signal")
    assert matches("apex.*.token.*", "apex.signal.token.solana")
    assert not matches("apex.*.token.*", "apex.signal.token.solana.extra")
    assert not matches("a.b", "a.b.c") and not matches("a.b.c", "a.b")
    assert overlaps("apex.signal.>", "apex.signal.token.*") and overlaps("apex.*.x", "apex.y.*")
    assert not overlaps("apex.signal.>", "apex.order.>") and not overlaps("a.b", "a.b.c")
    assert overlaps("a.>", "a.b.c") and not overlaps("a.>", "a")
