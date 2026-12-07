//! APEX DESK event bus.
//!
//! * [`Bus`]: typed publish / subscribe of [`apex_core::Envelope`]s.
//! * Backends: [`nats::NatsTransport`] (JetStream, primary),
//!   [`redis_streams::RedisTransport`] (fallback), [`memory::MemoryTransport`].
//! * Delivery is at-least-once; publishers attach an idempotency key that the broker
//!   deduplicates inside each stream's window; consumers make handlers
//!   effectively-once with [`dedup::process_once`].
//! * Poison messages go to `apex.dlq.<subject>`.

pub mod bus;
pub mod codec;
pub mod config;
pub mod dedup;
pub mod error;
pub mod memory;
pub mod nats;
pub mod redis_streams;
pub mod subject;
pub mod topology;
pub mod transport;

pub use bus::{Bus, Received, TypedSubscription};
pub use codec::Codec;
pub use config::{connect, Backend, BusConfig};
pub use dedup::{process_once, Claim, DedupStore, MemoryDedup, Processed, RedisDedup};
pub use error::{BusError, Result};
pub use topology::{StreamSpec, Topology};
pub use transport::{Acker, ConsumerSpec, DeliverPolicy, Delivery, OutboundMessage, PublishAck, Subscription, Transport};
