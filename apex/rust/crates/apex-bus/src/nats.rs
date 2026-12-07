//! NATS JetStream backend (primary). Deduplication uses JetStream's `Nats-Msg-Id`
//! header and each stream's duplicate window; consumers are pull consumers with
//! explicit acks.

use crate::codec::HDR_MSG_ID;
use crate::error::{BusError, Result};
use crate::subject;
use crate::topology::{Storage, Topology};
use crate::transport::{Acker, ConsumerSpec, DeliverPolicy, Delivery, OutboundMessage, PublishAck, Subscription, Transport};
use async_nats::jetstream::{self, consumer, message::PublishMessage, stream, AckKind};
use async_trait::async_trait;
use futures::StreamExt;
use std::time::Duration;

#[derive(Clone)]
pub struct NatsTransport {
    js: jetstream::Context,
}

fn t<E: std::fmt::Display>(e: E) -> BusError {
    BusError::Transport(e.to_string())
}

impl NatsTransport {
    pub async fn connect(url: &str, client_name: &str) -> Result<Self> {
        let client = async_nats::ConnectOptions::new()
            .name(client_name)
            .connection_timeout(Duration::from_secs(3))
            .connect(url)
            .await
            .map_err(t)?;
        Ok(Self { js: jetstream::new(client) })
    }

    pub fn from_client(client: async_nats::Client) -> Self {
        Self { js: jetstream::new(client) }
    }
}

#[async_trait]
impl Transport for NatsTransport {
    fn name(&self) -> &'static str {
        "nats"
    }

    async fn ensure_topology(&self, topology: &Topology) -> Result<()> {
        topology.validate()?;
        for s in &topology.streams {
            let config = stream::Config {
                name: s.name.clone(),
                subjects: s.subjects.clone(),
                retention: stream::RetentionPolicy::Limits,
                discard: stream::DiscardPolicy::Old,
                max_age: Duration::from_secs(s.max_age_secs),
                duplicate_window: Duration::from_secs(s.duplicate_window_secs),
                storage: match s.storage {
                    Storage::File => stream::StorageType::File,
                    Storage::Memory => stream::StorageType::Memory,
                },
                max_bytes: s.max_bytes,
                max_messages_per_subject: s.max_msgs_per_subject,
                num_replicas: s.replicas,
                ..Default::default()
            };
            self.js
                .create_or_update_stream(config)
                .await
                .map_err(|e| BusError::Transport(format!("stream {}: {e}", s.name)))?;
        }
        Ok(())
    }

    async fn publish(&self, msg: OutboundMessage) -> Result<PublishAck> {
        subject::validate_publish(&msg.subject)?;
        let mut headers = async_nats::HeaderMap::new();
        headers.insert(HDR_MSG_ID, msg.msg_id.as_str());
        for (k, v) in &msg.headers {
            if !k.eq_ignore_ascii_case(HDR_MSG_ID) {
                headers.insert(k.as_str(), v.as_str());
            }
        }
        let pending = self
            .js
            .send_publish(msg.subject.clone(), PublishMessage::build().payload(msg.payload).headers(headers))
            .await
            .map_err(t)?;
        let ack = pending.await.map_err(|e| {
            let text = e.to_string();
            if text.contains("no responders") || text.contains("NoResponders") {
                BusError::NoStream(msg.subject.clone())
            } else if text.to_ascii_lowercase().contains("timed out") {
                BusError::Timeout(text)
            } else {
                BusError::Transport(text)
            }
        })?;
        Ok(PublishAck { stream: ack.stream, sequence: ack.sequence, duplicate: ack.duplicate })
    }

    async fn subscribe(&self, spec: &ConsumerSpec) -> Result<Box<dyn Subscription>> {
        for f in &spec.filter_subjects {
            subject::validate_filter(f)?;
        }
        let stream = self.js.get_stream(&spec.stream).await.map_err(t)?;
        let durable = spec.durable.clone().filter(|d| !d.is_empty());
        let (filter_subject, filter_subjects) = match spec.filter_subjects.len() {
            0 => (String::new(), Vec::new()),
            1 => (spec.filter_subjects[0].clone(), Vec::new()),
            _ => (String::new(), spec.filter_subjects.clone()),
        };
        let config = consumer::pull::Config {
            durable_name: durable.clone(),
            name: durable.clone(),
            ack_policy: consumer::AckPolicy::Explicit,
            ack_wait: spec.ack_wait,
            max_deliver: spec.max_deliver.map(i64::from).unwrap_or(-1),
            filter_subject,
            filter_subjects,
            deliver_policy: match spec.deliver_policy {
                DeliverPolicy::All => consumer::DeliverPolicy::All,
                DeliverPolicy::New => consumer::DeliverPolicy::New,
            },
            max_ack_pending: i64::from(spec.max_ack_pending),
            // Ephemeral consumers vanish shortly after their subscriber does.
            inactive_threshold: if durable.is_some() { Duration::ZERO } else { Duration::from_secs(30) },
            ..Default::default()
        };
        let consumer: consumer::PullConsumer = match &durable {
            Some(name) => stream.get_or_create_consumer(name, config).await.map_err(t)?,
            None => stream.create_consumer(config).await.map_err(t)?,
        };
        let messages = consumer.stream().max_messages_per_batch(spec.batch.max(1) as usize).messages().await.map_err(t)?;
        Ok(Box::new(NatsSubscription { messages }))
    }

    async fn delete_consumer(&self, stream: &str, durable: &str) -> Result<()> {
        let s = self.js.get_stream(stream).await.map_err(t)?;
        match s.delete_consumer(durable).await {
            Ok(_) => Ok(()),
            Err(e) if e.to_string().contains("not found") => Ok(()),
            Err(e) => Err(t(e)),
        }
    }

    async fn delete_stream(&self, stream: &str) -> Result<()> {
        match self.js.delete_stream(stream).await {
            Ok(_) => Ok(()),
            Err(e) if e.to_string().contains("not found") => Ok(()),
            Err(e) => Err(t(e)),
        }
    }
}

struct NatsSubscription {
    messages: consumer::pull::Stream,
}

#[async_trait]
impl Subscription for NatsSubscription {
    async fn next(&mut self) -> Option<Result<Delivery>> {
        loop {
            let msg = match self.messages.next().await? {
                Ok(m) => m,
                Err(e) => {
                    // Missed heartbeats and similar are recoverable: the pull stream
                    // keeps going. Surface them for metrics, then keep pulling.
                    let text = e.to_string();
                    tracing::warn!(error = %text, "jetstream pull stream error");
                    metrics::counter!("apex_bus_transport_errors_total", "backend" => "nats").increment(1);
                    if text.contains("consumer deleted") || text.contains("ConsumerDeleted") {
                        return Some(Err(BusError::Closed));
                    }
                    continue;
                }
            };
            let (seq, delivered) = match msg.info() {
                Ok(info) => (info.stream_sequence, info.delivered.max(1) as u32),
                Err(e) => return Some(Err(BusError::Transport(format!("message info: {e}")))),
            };
            let headers = msg
                .headers
                .as_ref()
                .map(|h| h.iter().flat_map(|(k, vs)| vs.iter().map(move |v| (k.to_string(), v.as_str().to_owned()))).collect())
                .unwrap_or_default();
            return Some(Ok(Delivery {
                subject: msg.subject.to_string(),
                headers,
                payload: msg.payload.clone(),
                stream_sequence: seq,
                entry_id: seq.to_string(),
                delivered,
                acker: Box::new(NatsAcker { msg }),
            }));
        }
    }
}

struct NatsAcker {
    msg: jetstream::Message,
}

#[async_trait]
impl Acker for NatsAcker {
    async fn ack(&self) -> Result<()> {
        self.msg.ack().await.map_err(t)
    }

    async fn nak(&self, delay: Option<Duration>) -> Result<()> {
        self.msg.ack_with(AckKind::Nak(delay)).await.map_err(t)
    }

    async fn in_progress(&self) -> Result<()> {
        self.msg.ack_with(AckKind::Progress).await.map_err(t)
    }

    async fn term(&self) -> Result<()> {
        self.msg.ack_with(AckKind::Term).await.map_err(t)
    }
}
