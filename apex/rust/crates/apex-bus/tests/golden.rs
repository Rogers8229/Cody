//! Cross-language wire contract.
//!
//! Rust writes a fixed `TokenSignal` envelope to `apex/fixtures/bus/` in MessagePack
//! and JSON. The Python warm path's test decodes both and writes its own MessagePack
//! encoding of the same envelope, which this test decodes. A failure here means the
//! wire format changed: regenerate with `APEX_UPDATE_GOLDEN=1` *and* update Python.

use apex_bus::Codec;
use apex_core::chain::{Chain, Commitment, Venue};
use apex_core::envelope::{Envelope, Hop, SCHEMA_VERSION};
use apex_core::ids::IdempotencyKey;
use apex_core::signal::{LiquiditySnapshot, SignalKind, TokenMeta, TokenSignal};
use apex_core::trace::TraceContext;
use std::path::PathBuf;

fn fixtures() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../../fixtures/bus")
}

/// The golden envelope: values from a real Pump.fun launch (public mainnet data).
pub fn golden() -> Envelope<TokenSignal> {
    let signal = TokenSignal {
        chain: Chain::Solana,
        kind: SignalKind::Launch,
        venue: Venue::PumpFun,
        token: "FqipVXYc4HG8Nqi1GSUk6kxp1vxk2YDPnTB2vzVVpump".into(),
        pool: Some("5dYrkQohu86y76VTL2KAJ85DNT4Ncm88S6ASghReNw9k".into()),
        age_ms: 42,
        source: "solana.ws:primary".into(),
        tx: "4ALiovJmHKSZL2JMexampleSignatureForGoldenFixture111111111111111111".into(),
        slot: 478_285_890,
        commitment: Commitment::Processed,
        observed_at_ns: 1_796_583_120_123_456_789,
        block_time_s: Some(1_796_583_119),
        creator: Some("9iVupoSrT77t6mytm6qogczqC5aHH3EJLMwe2HMY63Gy".into()),
        meta: Some(TokenMeta {
            name: Some("Hashgate".into()),
            symbol: Some("HASHGATE".into()),
            uri: Some("https://example.invalid/hashgate.json".into()),
            token_program: Some("TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb".into()),
            decimals: Some(6),
            flags: vec!["token_2022".into()],
        }),
        liquidity: Some(LiquiditySnapshot {
            token_reserve: 1_073_000_000_000_000,
            quote_reserve: 30_000_000_000,
            quote_token: "So11111111111111111111111111111111111111112".into(),
            is_virtual: true,
        }),
    };
    Envelope {
        v: SCHEMA_VERSION,
        id: "0193a5e4-7e1f-7c3a-9b2d-5f6e7a8b9c0d".into(),
        key: IdempotencyKey::from_parts(&["solana", "pumpfun", "launch", "FqipVXYc4HG8Nqi1GSUk6kxp1vxk2YDPnTB2vzVVpump"]),
        kind: "token_signal".into(),
        producer: "scout.solana".into(),
        produced_ns: 1_796_583_120_123_456_789,
        trace: TraceContext {
            trace_id: "4bf92f3577b34da6a3ce929d0e0e4736".into(),
            span_id: "00f067aa0ba902b7".into(),
            sampled: true,
        },
        hops: vec![Hop { agent: "scout.solana".into(), at_ns: 1_796_583_120_123_456_789 }],
        payload: signal,
    }
}

fn check_or_write(name: &str, bytes: &[u8]) {
    let path = fixtures().join(name);
    if std::env::var("APEX_UPDATE_GOLDEN").is_ok() {
        std::fs::create_dir_all(fixtures()).unwrap();
        std::fs::write(&path, bytes).unwrap();
        return;
    }
    let committed = std::fs::read(&path).unwrap_or_else(|e| panic!("{}: {e} (run with APEX_UPDATE_GOLDEN=1)", path.display()));
    assert_eq!(committed, bytes, "{name} changed: the wire format is no longer what Python expects");
}

#[test]
fn rust_encoding_is_stable() {
    let env = golden();
    check_or_write("token_signal.rust.msgpack", &Codec::Msgpack.encode(&env).unwrap());
    let mut json = serde_json::to_vec_pretty(&env).unwrap();
    json.push(b'\n');
    check_or_write("token_signal.rust.json", &json);
}

#[test]
fn decodes_python_encoding() {
    let path = fixtures().join("token_signal.python.msgpack");
    let Ok(bytes) = std::fs::read(&path) else {
        panic!("{} missing: run the Python test suite (apex/python) to produce it", path.display());
    };
    let decoded: Envelope<TokenSignal> = Codec::Msgpack.decode(&bytes).expect("Python msgpack decodes in Rust");
    assert_eq!(decoded, golden());
}
