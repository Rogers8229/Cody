//! One behavioural suite, run unchanged against every backend.
//!
//! The in-memory backend always runs. NATS and Redis run when a server is given:
//!
//! ```text
//! APEX_TEST_NATS_URL=nats://127.0.0.1:4222 APEX_TEST_REDIS_URL=redis://127.0.0.1:6379 \
//!     cargo test -p apex-bus --test conformance
//! ```
//!
//! Each test runs in its own namespace (fresh subjects, streams and groups), so tests
//! can share a broker and run in parallel.

use apex_bus::codec::{HDR_CONTENT_TYPE, HDR_DLQ_REASON, HDR_KIND};
use apex_bus::{Bus, ConsumerSpec, DeliverPolicy, MemoryDedup, RedisDedup, Topology};
use apex_bus::memory::MemoryTransport;
use apex_bus::nats::NatsTransport;
use apex_bus::redis_streams::RedisTransport;
use apex_bus::{Received, Transport, TypedSubscription};
use apex_core::envelope::{Envelope, Message};
use apex_core::ids::IdempotencyKey;
use serde::{Deserialize, Serialize};
use std::collections::HashSet;
use std::sync::Arc;
use std::time::{Duration, Instant};

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
struct Ping {
    n: u64,
    text: String,
}
impl Message for Ping {
    const KIND: &'static str = "test_ping";
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
struct Other {
    x: u8,
}
impl Message for Other {
    const KIND: &'static str = "test_other";
}

const SUBJECT: &str = "apex.signal.test.ping";
const STREAM: &str = "APEX_SIGNALS";

fn test_topology(ns: &str) -> Topology {
    let base = Topology::default_apex();
    let keep = ["APEX_SIGNALS", "APEX_DLQ", "APEX_HEARTBEAT"];
    let streams = base
        .streams
        .into_iter()
        .filter(|s| keep.contains(&s.name.as_str()))
        // JetStream reserves max_bytes up front; keep test streams small.
        .map(|mut s| {
            s.max_bytes = 16 * 1024 * 1024;
            s
        })
        .collect();
    Topology { streams }.namespaced(ns)
}

async fn teardown(bus: &Bus) {
    for s in &bus.topology().streams {
        bus.transport().delete_stream(&s.name).await.expect("delete test stream");
    }
}

async fn finish(transport: Arc<dyn Transport>) -> Bus {
    let ns = format!("t{:012x}", fastrand::u64(..) & 0xffff_ffff_ffff);
    let bus = Bus::new(transport, test_topology(&ns)).with_namespace(ns);
    bus.ensure_topology().await.expect("topology");
    bus
}

async fn make_memory() -> Option<Bus> {
    Some(finish(Arc::new(MemoryTransport::new())).await)
}

async fn make_nats() -> Option<Bus> {
    let url = std::env::var("APEX_TEST_NATS_URL").ok()?;
    Some(finish(Arc::new(NatsTransport::connect(&url, "apex-conformance").await.expect("nats connect"))).await)
}

async fn make_redis() -> Option<Bus> {
    let url = std::env::var("APEX_TEST_REDIS_URL").ok()?;
    let prefix = format!("apextest{:08x}", fastrand::u32(..));
    Some(finish(Arc::new(RedisTransport::connect(&url, &prefix).await.expect("redis connect"))).await)
}

fn ping(n: u64) -> Envelope<Ping> {
    Envelope::new("conformance", IdempotencyKey::from_parts(&["ping", &n.to_string()]), Ping { n, text: format!("message {n}") })
}

fn spec(bus: &Bus, durable: &str) -> ConsumerSpec {
    ConsumerSpec::durable(bus.stream(STREAM), durable)
        .filter(bus.subject(SUBJECT))
        .ack_wait(Duration::from_secs(1))
        .max_deliver(Some(5))
        .instance("i1")
}

async fn recv<T: Message>(sub: &mut TypedSubscription<T>, within: Duration) -> Option<Received<T>> {
    match tokio::time::timeout(within, sub.next()).await {
        Ok(Some(Ok(r))) => Some(r),
        Ok(Some(Err(e))) => panic!("subscription error: {e}"),
        Ok(None) => None,
        Err(_) => None,
    }
}

mod cases {
    use super::*;

    pub async fn roundtrip(bus: Bus) {
        let mut sub = bus.subscribe::<Ping>(spec(&bus, "rt")).await.unwrap();
        let sent = ping(1);
        let ack = bus.publish(&bus.subject(SUBJECT), &sent).await.unwrap();
        assert!(!ack.duplicate);
        assert_eq!(ack.stream, bus.stream(STREAM));
        let got = recv(&mut sub, Duration::from_secs(5)).await.expect("delivered");
        assert_eq!(got.envelope, sent, "envelope survives the wire intact");
        assert_eq!(got.delivered, 1);
        assert_eq!(got.subject, bus.subject(SUBJECT));
        got.ack().await.unwrap();
    }

    pub async fn publisher_dedup(bus: Bus) {
        let mut sub = bus.subscribe::<Ping>(spec(&bus, "dd")).await.unwrap();
        let first = ping(7);
        let mut second = ping(7); // same business key, different message id and payload
        second.payload.text = "a later copy".into();
        assert!(!bus.publish(&bus.subject(SUBJECT), &first).await.unwrap().duplicate);
        assert!(bus.publish(&bus.subject(SUBJECT), &second).await.unwrap().duplicate, "broker flags the repeat");
        let got = recv(&mut sub, Duration::from_secs(5)).await.expect("one copy delivered");
        assert_eq!(got.envelope.payload.text, "message 7", "the first copy wins");
        got.ack().await.unwrap();
        assert!(recv(&mut sub, Duration::from_millis(1500)).await.is_none(), "the duplicate is never delivered");
    }

    pub async fn redelivery_after_ack_wait(bus: Bus) {
        let mut sub = bus.subscribe::<Ping>(spec(&bus, "rd")).await.unwrap();
        bus.publish(&bus.subject(SUBJECT), &ping(2)).await.unwrap();
        let first = recv(&mut sub, Duration::from_secs(5)).await.unwrap();
        assert_eq!(first.delivered, 1);
        let started = Instant::now();
        let again = recv(&mut sub, Duration::from_secs(6)).await.expect("redelivered after ack_wait");
        assert_eq!(again.envelope.payload.n, 2);
        assert_eq!(again.delivered, 2);
        assert!(started.elapsed() >= Duration::from_millis(800), "not before ack_wait: {:?}", started.elapsed());
        again.ack().await.unwrap();
        assert!(recv(&mut sub, Duration::from_millis(2500)).await.is_none(), "acked: no further deliveries");
    }

    pub async fn nak_with_delay(bus: Bus) {
        let mut sub = bus.subscribe::<Ping>(spec(&bus, "nk").ack_wait(Duration::from_secs(5))).await.unwrap();
        bus.publish(&bus.subject(SUBJECT), &ping(3)).await.unwrap();
        let first = recv(&mut sub, Duration::from_secs(5)).await.unwrap();
        let t = Instant::now();
        first.nak(Some(Duration::from_millis(300))).await.unwrap();
        let again = recv(&mut sub, Duration::from_secs(4)).await.expect("redelivered after the nak delay");
        let waited = t.elapsed();
        assert!(waited >= Duration::from_millis(250), "too early: {waited:?}");
        assert!(waited < Duration::from_millis(4000), "should not wait for ack_wait: {waited:?}");
        assert_eq!(again.delivered, 2);
        again.ack().await.unwrap();
    }

    pub async fn max_deliver_bounds_retries(bus: Bus) {
        let mut sub = bus.subscribe::<Ping>(spec(&bus, "md").max_deliver(Some(2))).await.unwrap();
        bus.publish(&bus.subject(SUBJECT), &ping(4)).await.unwrap();
        let a = recv(&mut sub, Duration::from_secs(5)).await.unwrap();
        let b = recv(&mut sub, Duration::from_secs(6)).await.unwrap();
        assert_eq!((a.delivered, b.delivered), (1, 2));
        assert!(recv(&mut sub, Duration::from_millis(3000)).await.is_none(), "no third attempt");
    }

    pub async fn term_stops_redelivery(bus: Bus) {
        let mut sub = bus.subscribe::<Ping>(spec(&bus, "tm")).await.unwrap();
        bus.publish(&bus.subject(SUBJECT), &ping(5)).await.unwrap();
        recv(&mut sub, Duration::from_secs(5)).await.unwrap().term().await.unwrap();
        assert!(recv(&mut sub, Duration::from_millis(2500)).await.is_none());
    }

    pub async fn competing_consumers_split_work(bus: Bus) {
        // batch 1: each pull takes one message, so work spreads across the group
        let mut a = bus.subscribe::<Ping>(spec(&bus, "cc").instance("a").batch(1)).await.unwrap();
        let mut b = bus.subscribe::<Ping>(spec(&bus, "cc").instance("b").batch(1)).await.unwrap();
        for n in 0..40 {
            bus.publish(&bus.subject(SUBJECT), &ping(100 + n)).await.unwrap();
        }
        let mut seen = HashSet::new();
        let (mut from_a, mut from_b) = (0, 0);
        let deadline = Instant::now() + Duration::from_secs(15);
        while seen.len() < 40 && Instant::now() < deadline {
            tokio::select! {
                Some(r) = recv_some(&mut a) => { from_a += 1; assert!(seen.insert(r.envelope.payload.n), "duplicate delivery"); r.ack().await.unwrap(); }
                Some(r) = recv_some(&mut b) => { from_b += 1; assert!(seen.insert(r.envelope.payload.n), "duplicate delivery"); r.ack().await.unwrap(); }
            }
        }
        assert_eq!(seen.len(), 40, "every message delivered exactly once across the group");
        assert!(from_a > 0 && from_b > 0, "both consumers got work: a={from_a} b={from_b}");
    }

    async fn recv_some(sub: &mut TypedSubscription<Ping>) -> Option<Received<Ping>> {
        recv(sub, Duration::from_millis(500)).await
    }

    pub async fn separate_groups_each_see_everything(bus: Bus) {
        let mut a = bus.subscribe::<Ping>(spec(&bus, "fa")).await.unwrap();
        let mut b = bus.subscribe::<Ping>(spec(&bus, "fb")).await.unwrap();
        for n in 0..5 {
            bus.publish(&bus.subject(SUBJECT), &ping(200 + n)).await.unwrap();
        }
        for sub in [&mut a, &mut b] {
            let mut got = Vec::new();
            while got.len() < 5 {
                let r = recv(sub, Duration::from_secs(5)).await.expect("fan-out delivery");
                got.push(r.envelope.payload.n);
                r.ack().await.unwrap();
            }
            assert_eq!(got, vec![200, 201, 202, 203, 204], "in publish order");
        }
    }

    pub async fn wildcard_filters(bus: Bus) {
        let spec = ConsumerSpec::durable(bus.stream(STREAM), "wc")
            .filter(bus.subject("apex.signal.>"))
            .ack_wait(Duration::from_secs(5))
            .instance("i1");
        let mut sub = bus.subscribe::<Ping>(spec).await.unwrap();
        let subjects = ["apex.signal.token.solana", "apex.signal.sentiment", "apex.signal.smartmoney.base"];
        for (i, s) in subjects.iter().enumerate() {
            bus.publish(&bus.subject(s), &ping(300 + i as u64)).await.unwrap();
        }
        let mut got = HashSet::new();
        for _ in 0..3 {
            let r = recv(&mut sub, Duration::from_secs(6)).await.expect("wildcard delivery");
            got.insert(r.subject.clone());
            r.ack().await.unwrap();
        }
        let want: HashSet<String> = subjects.iter().map(|s| bus.subject(s)).collect();
        assert_eq!(got, want);
    }

    pub async fn crash_and_resume(bus: Bus) {
        bus.publish(&bus.subject(SUBJECT), &ping(6)).await.unwrap();
        {
            let mut sub = bus.subscribe::<Ping>(spec(&bus, "cr")).await.unwrap();
            let r = recv(&mut sub, Duration::from_secs(5)).await.unwrap();
            assert_eq!(r.delivered, 1);
            // the process "crashes": subscription and delivery dropped without an ack
        }
        let mut sub = bus.subscribe::<Ping>(spec(&bus, "cr")).await.unwrap();
        let r = recv(&mut sub, Duration::from_secs(8)).await.expect("unacked message survives the crash");
        assert_eq!(r.envelope.payload.n, 6);
        assert_eq!(r.delivered, 2, "counted as a redelivery");
        r.ack().await.unwrap();
    }

    pub async fn deliver_new_only(bus: Bus) {
        bus.publish(&bus.subject(SUBJECT), &ping(8)).await.unwrap();
        tokio::time::sleep(Duration::from_millis(20)).await;
        let mut sub = bus.subscribe::<Ping>(spec(&bus, "dn").deliver(DeliverPolicy::New)).await.unwrap();
        bus.publish(&bus.subject(SUBJECT), &ping(9)).await.unwrap();
        let r = recv(&mut sub, Duration::from_secs(5)).await.expect("new message delivered");
        assert_eq!(r.envelope.payload.n, 9);
        r.ack().await.unwrap();
        assert!(recv(&mut sub, Duration::from_millis(1000)).await.is_none());
    }

    pub async fn poison_goes_to_dlq(bus: Bus) {
        let mut sub = bus.subscribe::<Ping>(spec(&bus, "ps")).await.unwrap();
        let dlq_subject = bus.dlq_subject(&bus.subject(SUBJECT));
        let mut dlq = bus
            .subscribe_raw(ConsumerSpec::durable(bus.stream("APEX_DLQ"), "dlq").filter(dlq_subject.clone()).instance("i1"))
            .await
            .unwrap();
        let headers = vec![
            (HDR_CONTENT_TYPE.to_owned(), "application/msgpack".to_owned()),
            (HDR_KIND.to_owned(), Ping::KIND.to_owned()),
        ];
        bus.publish_bytes(&bus.subject(SUBJECT), "poison-1", headers, bytes::Bytes::from_static(b"\xc1not msgpack"))
            .await
            .unwrap();
        bus.publish(&bus.subject(SUBJECT), &ping(10)).await.unwrap();
        let r = recv(&mut sub, Duration::from_secs(5)).await.expect("the good message still flows");
        assert_eq!(r.envelope.payload.n, 10);
        r.ack().await.unwrap();
        let d = tokio::time::timeout(Duration::from_secs(5), dlq.next()).await.unwrap().unwrap().unwrap();
        assert_eq!(d.subject, dlq_subject);
        assert_eq!(&d.payload[..], b"\xc1not msgpack");
        let reason = apex_bus::codec::header(&d.headers, HDR_DLQ_REASON).unwrap();
        assert!(reason.contains("decode"), "{reason}");
        d.acker.ack().await.unwrap();
    }

    pub async fn other_kinds_are_skipped(bus: Bus) {
        let mut sub = bus.subscribe::<Ping>(spec(&bus, "ok")).await.unwrap();
        let other = Envelope::new("conformance", IdempotencyKey::new("other-1"), Other { x: 1 });
        bus.publish(&bus.subject(SUBJECT), &other).await.unwrap();
        bus.publish(&bus.subject(SUBJECT), &ping(11)).await.unwrap();
        let r = recv(&mut sub, Duration::from_secs(5)).await.unwrap();
        assert_eq!(r.envelope.payload.n, 11);
        r.ack().await.unwrap();
        assert!(recv(&mut sub, Duration::from_millis(2000)).await.is_none(), "the other kind was acked, not redelivered");
    }

    pub async fn ordering_single_consumer(bus: Bus) {
        let mut sub = bus.subscribe::<Ping>(spec(&bus, "or")).await.unwrap();
        for n in 0..100 {
            bus.publish(&bus.subject(SUBJECT), &ping(1000 + n)).await.unwrap();
        }
        for n in 0..100 {
            let r = recv(&mut sub, Duration::from_secs(5)).await.expect("in-order delivery");
            assert_eq!(r.envelope.payload.n, 1000 + n);
            r.ack().await.unwrap();
        }
    }

    /// Callers use select!/timeout around next(); a cancelled receive must not strand
    /// a message until ack_wait (it would arrive late, counted as a redelivery).
    pub async fn cancelled_receives_lose_nothing(bus: Bus) {
        let mut sub = bus.subscribe::<Ping>(spec(&bus, "cx").ack_wait(Duration::from_secs(30))).await.unwrap();
        let publisher = bus.clone();
        let pub_task = tokio::spawn(async move {
            for n in 0..30 {
                publisher.publish(&publisher.subject(SUBJECT), &ping(500 + n)).await.unwrap();
                tokio::time::sleep(Duration::from_millis(3)).await;
            }
        });
        let mut got = Vec::new();
        let deadline = Instant::now() + Duration::from_secs(10);
        while got.len() < 30 && Instant::now() < deadline {
            // a very short timeout cancels most receives mid-flight
            if let Ok(Some(Ok(r))) = tokio::time::timeout(Duration::from_micros(300), sub.next()).await {
                assert_eq!(r.delivered, 1, "message {} was stranded and redelivered", r.envelope.payload.n);
                got.push(r.envelope.payload.n);
                r.ack().await.unwrap();
            }
        }
        pub_task.await.unwrap();
        assert_eq!(got, (500..530).collect::<Vec<_>>(), "all delivered once, in order, despite cancellation");
    }

    pub async fn latency_profile(bus: Bus) {
        let mut sub = bus.subscribe::<Ping>(spec(&bus, "lat").deliver(DeliverPolicy::New)).await.unwrap();
        let n = 2000u64;
        let publisher = bus.clone();
        let started = Instant::now();
        let pub_task = tokio::spawn(async move {
            let mut publish_us = Vec::with_capacity(n as usize);
            for i in 0..n {
                let t = Instant::now();
                publisher.publish(&publisher.subject(SUBJECT), &ping(10_000 + i)).await.unwrap();
                publish_us.push(t.elapsed().as_micros() as u64);
            }
            publish_us
        });
        let mut e2e_us = Vec::with_capacity(n as usize);
        while (e2e_us.len() as u64) < n {
            let r = recv(&mut sub, Duration::from_secs(10)).await.expect("latency run delivery");
            e2e_us.push(r.envelope.age_ns() / 1000);
            r.ack().await.unwrap();
        }
        let mut publish_us = pub_task.await.unwrap();
        let total = started.elapsed();
        let pct = |v: &mut Vec<u64>, p: f64| {
            v.sort_unstable();
            v[((v.len() as f64 - 1.0) * p).round() as usize]
        };
        let (pub50, pub99) = (pct(&mut publish_us, 0.50), pct(&mut publish_us, 0.99));
        let (e50, e99, emax) = (pct(&mut e2e_us, 0.50), pct(&mut e2e_us, 0.99), pct(&mut e2e_us, 1.0));
        println!(
            "LATENCY backend={} n={n} publish_ack_us p50={pub50} p99={pub99} | publish->receive_us p50={e50} p99={e99} max={emax} | throughput={:.0} msg/s",
            bus.backend(),
            n as f64 / total.as_secs_f64()
        );
        assert!(e99 < 100_000, "p99 publish->receive {e99}us exceeds 100ms");
    }
}

macro_rules! backend_suite {
    ($module:ident, $make:expr) => {
        mod $module {
            use super::*;
            macro_rules! case {
                ($name:ident) => {
                    #[tokio::test(flavor = "multi_thread", worker_threads = 4)]
                    async fn $name() {
                        let Some(bus) = $make.await else {
                            eprintln!("{} backend not configured; skipping", stringify!($module));
                            return;
                        };
                        cases::$name(bus.clone()).await;
                        teardown(&bus).await;
                    }
                };
            }
            case!(roundtrip);
            case!(publisher_dedup);
            case!(redelivery_after_ack_wait);
            case!(nak_with_delay);
            case!(max_deliver_bounds_retries);
            case!(term_stops_redelivery);
            case!(competing_consumers_split_work);
            case!(separate_groups_each_see_everything);
            case!(wildcard_filters);
            case!(crash_and_resume);
            case!(deliver_new_only);
            case!(poison_goes_to_dlq);
            case!(other_kinds_are_skipped);
            case!(ordering_single_consumer);
            case!(cancelled_receives_lose_nothing);
            case!(latency_profile);
        }
    };
}

backend_suite!(memory, make_memory());
backend_suite!(nats, make_nats());
backend_suite!(redis, make_redis());

/// Two processes sharing a Redis dedup store: only one runs the handler.
#[tokio::test]
async fn redis_dedup_store_is_shared_across_processes() {
    let Ok(url) = std::env::var("APEX_TEST_REDIS_URL") else { return };
    let prefix = format!("apexdedup{:08x}", fastrand::u32(..));
    let a = RedisDedup::connect(&url, &prefix).await.unwrap();
    let b = RedisDedup::connect(&url, &prefix).await.unwrap();
    use apex_bus::{Claim, DedupStore};
    let lease = Duration::from_millis(300);
    assert_eq!(a.claim("exec", "ord_1", lease).await.unwrap(), Claim::Acquired);
    assert_eq!(b.claim("exec", "ord_1", lease).await.unwrap(), Claim::InFlight);
    tokio::time::sleep(Duration::from_millis(350)).await;
    assert_eq!(b.claim("exec", "ord_1", lease).await.unwrap(), Claim::Acquired, "lease expired: b takes over");
    b.complete("exec", "ord_1", Duration::from_secs(60)).await.unwrap();
    assert_eq!(a.claim("exec", "ord_1", lease).await.unwrap(), Claim::Done);
    a.release("exec", "ord_1").await.unwrap();
    assert_eq!(a.claim("exec", "ord_1", lease).await.unwrap(), Claim::Done);
    let _ = MemoryDedup::new();
}
