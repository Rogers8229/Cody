//! The backend contract. Three implementations: NATS JetStream (primary), Redis
//! Streams (fallback), in-memory (tests, single-process paper runs). All three give
//! the same guarantees, and one conformance suite checks them all:
//!
//! * **At-least-once.** A delivery stays pending until acked; unacked deliveries are
//!   redelivered after `ack_wait`, including to a new subscriber after a crash.
//! * **Publisher idempotency.** A publish whose `msg_id` repeats inside the stream's
//!   duplicate window is acknowledged with `duplicate = true` and not stored again.
//! * **Bounded retries.** After `max_deliver` attempts a message is not redelivered.
//! * **Competing consumers.** Subscribers sharing a durable name split the work;
//!   different durable names each see every message.

use crate::error::Result;
use crate::topology::Topology;
use async_trait::async_trait;
use bytes::Bytes;
use serde::{Deserialize, Serialize};
use std::time::Duration;

#[derive(Debug, Clone)]
pub struct OutboundMessage {
    pub subject: String,
    /// Idempotency key; the broker drops repeats inside the duplicate window.
    pub msg_id: String,
    pub headers: Vec<(String, String)>,
    pub payload: Bytes,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PublishAck {
    pub stream: String,
    /// Stream sequence (NATS, memory) or the millisecond part of the entry id (Redis).
    pub sequence: u64,
    /// The broker already held a message with this idempotency key.
    pub duplicate: bool,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum DeliverPolicy {
    /// Every message still retained in the stream.
    #[default]
    All,
    /// Only messages published after the consumer was created.
    New,
}

#[derive(Debug, Clone)]
pub struct ConsumerSpec {
    /// Logical stream name from the topology.
    pub stream: String,
    /// Durable consumer group. `None` creates an ephemeral consumer that is removed
    /// when the subscription is dropped.
    pub durable: Option<String>,
    /// Subject filters; empty means every subject of the stream.
    pub filter_subjects: Vec<String>,
    pub ack_wait: Duration,
    /// Total delivery attempts per message; `None` = unlimited.
    pub max_deliver: Option<u32>,
    pub deliver_policy: DeliverPolicy,
    /// Most unacked deliveries outstanding at once for this consumer.
    pub max_ack_pending: u32,
    /// This subscriber's name within the group (Redis consumer name).
    pub instance: String,
    /// Messages fetched per pull. Large batches cut round trips; small batches spread
    /// work evenly across competing consumers (a fetched batch is pending on the
    /// fetcher until acked or `ack_wait` expires).
    pub batch: u32,
}

impl ConsumerSpec {
    pub fn durable(stream: impl Into<String>, durable: impl Into<String>) -> Self {
        Self {
            stream: stream.into(),
            durable: Some(durable.into()),
            filter_subjects: Vec::new(),
            ack_wait: Duration::from_secs(30),
            max_deliver: Some(5),
            deliver_policy: DeliverPolicy::All,
            max_ack_pending: 1000,
            instance: default_instance(),
            batch: 64,
        }
    }

    pub fn ephemeral(stream: impl Into<String>) -> Self {
        Self { durable: None, ..Self::durable(stream, "") }
    }

    pub fn filter(mut self, subject: impl Into<String>) -> Self {
        self.filter_subjects.push(subject.into());
        self
    }

    pub fn ack_wait(mut self, d: Duration) -> Self {
        self.ack_wait = d;
        self
    }

    pub fn max_deliver(mut self, n: Option<u32>) -> Self {
        self.max_deliver = n;
        self
    }

    pub fn deliver(mut self, p: DeliverPolicy) -> Self {
        self.deliver_policy = p;
        self
    }

    pub fn instance(mut self, name: impl Into<String>) -> Self {
        self.instance = name.into();
        self
    }

    pub fn max_ack_pending(mut self, n: u32) -> Self {
        self.max_ack_pending = n;
        self
    }

    pub fn batch(mut self, n: u32) -> Self {
        self.batch = n.max(1);
        self
    }
}

/// `<hostname>-<pid>`: stable for a process, distinct across processes.
pub fn default_instance() -> String {
    let host = std::env::var("HOSTNAME").ok().filter(|h| !h.is_empty()).unwrap_or_else(|| "host".into());
    format!("{host}-{}", std::process::id())
}

#[async_trait]
pub trait Acker: Send + Sync {
    /// Processing finished; never redeliver.
    async fn ack(&self) -> Result<()>;
    /// Processing failed; redeliver after `delay` (immediately when `None`).
    async fn nak(&self, delay: Option<Duration>) -> Result<()>;
    /// Still working: restart the `ack_wait` clock.
    async fn in_progress(&self) -> Result<()>;
    /// Give up on this message without redelivery.
    async fn term(&self) -> Result<()>;
}

pub struct Delivery {
    pub subject: String,
    pub headers: Vec<(String, String)>,
    pub payload: Bytes,
    pub stream_sequence: u64,
    /// Backend id of this entry (stream sequence, Redis entry id).
    pub entry_id: String,
    /// Delivery attempt, starting at 1.
    pub delivered: u32,
    pub acker: Box<dyn Acker>,
}

impl std::fmt::Debug for Delivery {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("Delivery")
            .field("subject", &self.subject)
            .field("entry_id", &self.entry_id)
            .field("delivered", &self.delivered)
            .field("bytes", &self.payload.len())
            .finish()
    }
}

#[async_trait]
pub trait Subscription: Send {
    /// The next delivery. `None` once the subscription can no longer deliver.
    async fn next(&mut self) -> Option<Result<Delivery>>;
}

#[async_trait]
pub trait Transport: Send + Sync + 'static {
    fn name(&self) -> &'static str;
    /// Create or update every stream in the topology.
    async fn ensure_topology(&self, topology: &Topology) -> Result<()>;
    async fn publish(&self, msg: OutboundMessage) -> Result<PublishAck>;
    async fn subscribe(&self, spec: &ConsumerSpec) -> Result<Box<dyn Subscription>>;
    /// Remove a durable consumer group and its pending state.
    async fn delete_consumer(&self, stream: &str, durable: &str) -> Result<()>;
    /// Remove a stream with its messages and consumers (namespace teardown).
    async fn delete_stream(&self, stream: &str) -> Result<()>;
}
