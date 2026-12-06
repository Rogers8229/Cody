//! The message envelope carried on the event bus.
//!
//! The envelope is the canonical record: it travels whole in the message body, so a
//! message read back from a dead-letter queue, a replay, or a golden fixture is
//! self-describing. Transports additionally copy a few fields into headers
//! (idempotency key, traceparent, kind) for routing and broker-side deduplication.

use crate::ids::{new_message_id, IdempotencyKey};
use crate::time::{nanos_since, unix_nanos};
use crate::trace::TraceContext;
use serde::de::DeserializeOwned;
use serde::{Deserialize, Serialize};

/// Envelope layout version. Bump on any incompatible change to `Envelope` itself.
pub const SCHEMA_VERSION: u16 = 1;

/// Hops beyond this are dropped (oldest kept) so a feedback loop cannot grow a
/// message without bound.
pub const MAX_HOPS: usize = 16;

/// A payload type that may travel on the bus.
pub trait Message: Serialize + DeserializeOwned + Send + Sync + 'static {
    /// Stable payload type name, e.g. `"token_signal"`.
    const KIND: &'static str;
}

/// One stage the causal chain passed through, for per-hop latency attribution.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Hop {
    pub agent: String,
    pub at_ns: u64,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Envelope<T> {
    /// Envelope schema version ([`SCHEMA_VERSION`]).
    pub v: u16,
    /// Unique id of this message copy (UUIDv7). Not used for deduplication.
    pub id: String,
    /// Business identity of the event; equal keys are the same event.
    pub key: IdempotencyKey,
    /// Payload type name ([`Message::KIND`]).
    pub kind: String,
    /// Agent that produced this message.
    pub producer: String,
    /// Wall-clock production time, Unix nanoseconds.
    pub produced_ns: u64,
    pub trace: TraceContext,
    #[serde(default)]
    pub hops: Vec<Hop>,
    pub payload: T,
}

impl<T: Message> Envelope<T> {
    /// Start a new causal chain.
    pub fn new(producer: impl Into<String>, key: IdempotencyKey, payload: T) -> Self {
        let producer = producer.into();
        let now = unix_nanos();
        Self {
            v: SCHEMA_VERSION,
            id: new_message_id(),
            key,
            kind: T::KIND.to_owned(),
            hops: vec![Hop { agent: producer.clone(), at_ns: now }],
            producer,
            produced_ns: now,
            trace: TraceContext::new_root(),
            payload,
        }
    }

    /// Continue the causal chain of `parent`: same trace, new span, hops extended.
    pub fn caused_by<P>(parent: &Envelope<P>, producer: impl Into<String>, key: IdempotencyKey, payload: T) -> Self {
        let producer = producer.into();
        let now = unix_nanos();
        let mut hops = parent.hops.clone();
        hops.push(Hop { agent: producer.clone(), at_ns: now });
        if hops.len() > MAX_HOPS {
            hops.drain(1..hops.len() - (MAX_HOPS - 1));
        }
        Self {
            v: SCHEMA_VERSION,
            id: new_message_id(),
            key,
            kind: T::KIND.to_owned(),
            producer,
            produced_ns: now,
            trace: parent.trace.child(),
            hops,
            payload,
        }
    }
}

impl<T> Envelope<T> {
    /// Nanoseconds since production (wall clock; saturates at 0 under clock skew).
    pub fn age_ns(&self) -> u64 {
        nanos_since(self.produced_ns)
    }

    /// Latency of each hop: `(agent, ns since the previous hop)`.
    pub fn hop_latencies(&self) -> Vec<(&str, u64)> {
        self.hops
            .windows(2)
            .map(|w| (w[1].agent.as_str(), w[1].at_ns.saturating_sub(w[0].at_ns)))
            .collect()
    }

    /// Nanoseconds from the first hop of the chain to now.
    pub fn chain_age_ns(&self) -> u64 {
        self.hops.first().map(|h| nanos_since(h.at_ns)).unwrap_or_else(|| self.age_ns())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
    struct Ping {
        n: u64,
    }
    impl Message for Ping {
        const KIND: &'static str = "ping";
    }

    #[test]
    fn causal_chain_keeps_trace_and_extends_hops() {
        let root = Envelope::new("scout", IdempotencyKey::new("k1"), Ping { n: 1 });
        assert_eq!(root.kind, "ping");
        assert_eq!(root.hops.len(), 1);
        let child = Envelope::caused_by(&root, "strategist", IdempotencyKey::new("k2"), Ping { n: 2 });
        assert_eq!(child.trace.trace_id, root.trace.trace_id);
        assert_ne!(child.trace.span_id, root.trace.span_id);
        assert_eq!(child.hops.len(), 2);
        assert_eq!(child.hop_latencies().len(), 1);
        assert_eq!(child.hop_latencies()[0].0, "strategist");
    }

    #[test]
    fn hops_are_bounded() {
        let mut e = Envelope::new("a0", IdempotencyKey::new("k"), Ping { n: 0 });
        for i in 1..40 {
            e = Envelope::caused_by(&e, format!("a{i}"), IdempotencyKey::new("k"), Ping { n: i });
        }
        assert_eq!(e.hops.len(), MAX_HOPS);
        assert_eq!(e.hops[0].agent, "a0", "the origin hop is always kept");
        assert_eq!(e.hops.last().unwrap().agent, "a39");
    }

    #[test]
    fn msgpack_roundtrip_uses_named_fields() {
        let e = Envelope::new("scout", IdempotencyKey::new("k1"), Ping { n: 7 });
        let bytes = rmp_serde::to_vec_named(&e).unwrap();
        let back: Envelope<Ping> = rmp_serde::from_slice(&bytes).unwrap();
        assert_eq!(back, e);
        // named encoding: field names are present in the bytes
        assert!(bytes.windows(7).any(|w| w == b"payload"));
    }
}
