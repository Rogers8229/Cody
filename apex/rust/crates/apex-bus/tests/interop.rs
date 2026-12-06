//! Live Rust <-> Python interop over real brokers.
//!
//! Runs when `APEX_TEST_INTEROP=1` and a broker URL is set; uses the Python in
//! `APEX_PYTHON` (default `python3`) with `apex/python` on `PYTHONPATH`:
//!
//! ```text
//! APEX_TEST_INTEROP=1 APEX_PYTHON=/path/to/venv/bin/python \
//! APEX_TEST_NATS_URL=nats://127.0.0.1:4222 APEX_TEST_REDIS_URL=redis://127.0.0.1:6379 \
//!     cargo test -p apex-bus --test interop
//! ```

use apex_bus::{connect, Backend, BusConfig, ConsumerSpec};
use apex_core::chain::{Chain, Commitment, Venue};
use apex_core::envelope::Envelope;
use apex_core::signal::{LiquiditySnapshot, SignalKind, TokenMeta, TokenSignal};
use std::path::PathBuf;
use std::process::Command;
use std::time::{Duration, Instant};

fn python_dir() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../../python")
}

fn python(args: &[&str]) -> (bool, String, String) {
    let py = std::env::var("APEX_PYTHON").unwrap_or_else(|_| "python3".into());
    let out = Command::new(py)
        .args(["-m", "apex_warm.tools.interop"])
        .args(args)
        .env("PYTHONPATH", python_dir())
        .output()
        .expect("spawn python");
    (out.status.success(), String::from_utf8_lossy(&out.stdout).into_owned(), String::from_utf8_lossy(&out.stderr).into_owned())
}

fn signal(i: u64) -> TokenSignal {
    TokenSignal {
        chain: Chain::Solana,
        kind: SignalKind::Launch,
        venue: Venue::PumpFun,
        token: format!("RustToken{i:04}"),
        pool: Some(format!("RustPool{i:04}")),
        age_ms: i,
        source: "rust-interop".into(),
        tx: format!("rust-sig-{i}"),
        slot: 2_000 + i,
        commitment: Commitment::Processed,
        observed_at_ns: apex_core::time::unix_nanos(),
        block_time_s: None,
        creator: None,
        meta: Some(TokenMeta {
            name: Some(format!("Rust {i}")),
            symbol: Some("RUST".into()),
            uri: None,
            token_program: Some("TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb".into()),
            decimals: Some(6),
            flags: vec!["token_2022".into()],
        }),
        liquidity: Some(LiquiditySnapshot {
            token_reserve: 1_073_000_000_000_000 + u128::from(i),
            quote_reserve: 30_000_000_000,
            quote_token: "So11111111111111111111111111111111111111112".into(),
            is_virtual: true,
        }),
    }
}

async fn interop(backend: Backend, url: &str) {
    let ns = format!("x{:010x}", fastrand::u64(..) & 0xff_ffff_ffff);
    let prefix = format!("interop{:08x}", fastrand::u32(..));
    let mut cfg = BusConfig { backend, namespace: Some(ns.clone()), redis_prefix: prefix.clone(), ..BusConfig::default() };
    let backend_name = match backend {
        Backend::Nats => {
            cfg.nats_url = url.into();
            "nats"
        }
        _ => {
            cfg.redis_url = Some(url.into());
            "redis"
        }
    };
    let bus = connect(&cfg).await.expect("bus");
    let subject = bus.subject("apex.signal.token.solana");
    let n = 20u64;

    // Rust -> Python
    for i in 0..n {
        let s = signal(i);
        bus.publish(&subject, &Envelope::new("rust-interop", s.idempotency_key(), s)).await.unwrap();
    }
    let common = ["--backend", backend_name, "--url", url, "--namespace", &ns, "--prefix", &prefix, "--count", "20"];
    let (ok, consumed, err) = python(&[&["consume"][..], &common[..], &["--expect-producer", "rust-interop"]].concat());
    assert!(ok, "python consumer failed: {consumed} {err}");
    assert!(consumed.contains("\"received\": 20"), "{consumed}");
    let out = consumed;

    // Python -> Rust
    let mut sub = bus
        .subscribe::<TokenSignal>(
            ConsumerSpec::durable(bus.stream("APEX_SIGNALS"), "rust-interop").filter(subject.clone()).instance("rust"),
        )
        .await
        .unwrap();
    // skip the 20 Rust-produced messages this durable also sees (deliver policy: all)
    let (ok, published, err) = python(&[&["publish"][..], &common[..]].concat());
    assert!(ok, "python publisher failed: {published} {err}");
    let mut from_python = 0;
    let deadline = Instant::now() + Duration::from_secs(20);
    while from_python < n && Instant::now() < deadline {
        let Ok(Some(Ok(r))) = tokio::time::timeout(Duration::from_secs(5), sub.next()).await else { continue };
        if r.envelope.producer == "python-interop" {
            let p = &r.envelope.payload;
            assert_eq!((p.chain, p.kind, p.venue), (Chain::Solana, SignalKind::Launch, Venue::PumpFun));
            assert!(p.token.starts_with("InteropToken"));
            assert!(p.liquidity.as_ref().unwrap().token_reserve >= 1_073_000_000_000_000);
            assert_eq!(p.meta.as_ref().unwrap().decimals, Some(6));
            assert_eq!(r.envelope.key, p.idempotency_key(), "Python builds the same semantic key as Rust");
            from_python += 1;
        }
        r.ack().await.unwrap();
    }
    assert_eq!(from_python, n, "every Python-published signal decoded in Rust");
    println!("INTEROP {backend_name}: rust->python {} | python->rust {from_python}/{n} decoded", out.trim());
    for s in &bus.topology().streams {
        bus.transport().delete_stream(&s.name).await.unwrap();
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn rust_python_interop_nats() {
    let (Ok(_), Ok(url)) = (std::env::var("APEX_TEST_INTEROP"), std::env::var("APEX_TEST_NATS_URL")) else { return };
    interop(Backend::Nats, &url).await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn rust_python_interop_redis() {
    let (Ok(_), Ok(url)) = (std::env::var("APEX_TEST_INTEROP"), std::env::var("APEX_TEST_REDIS_URL")) else { return };
    interop(Backend::Redis, &url).await;
}
