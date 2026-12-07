//! Typed facade over a [`Transport`]: publish envelopes, receive typed envelopes,
//! dead-letter poison messages, record metrics.

use crate::codec::{
    decode_body, header, Codec, HDR_CONTENT_TYPE, HDR_DLQ_REASON, HDR_DLQ_SUBJECT, HDR_KIND, HDR_MSG_ID,
    HDR_PRODUCED_NS, HDR_TRACEPARENT,
};
use crate::error::{BusError, Result};
use crate::topology::Topology;
use crate::transport::{Acker, ConsumerSpec, OutboundMessage, PublishAck, Subscription, Transport};
use apex_core::envelope::{Envelope, Message};
use apex_core::ids::IdempotencyKey;
use apex_core::time::nanos_since;
use bytes::Bytes;
use std::marker::PhantomData;
use std::sync::Arc;
use std::time::{Duration, Instant};

#[derive(Clone)]
pub struct Bus {
    transport: Arc<dyn Transport>,
    topology: Arc<Topology>,
    codec: Codec,
    namespace: Option<Arc<str>>,
    publish_retries: u32,
}

impl Bus {
    pub fn new(transport: Arc<dyn Transport>, topology: Topology) -> Self {
        Self { transport, topology: Arc::new(topology), codec: Codec::default(), namespace: None, publish_retries: 3 }
    }

    pub fn with_codec(mut self, codec: Codec) -> Self {
        self.codec = codec;
        self
    }

    /// Prefix every subject and stream (isolated test runs or parallel paper desks on
    /// one broker). The topology must have been namespaced the same way.
    pub fn with_namespace(mut self, ns: impl Into<String>) -> Self {
        self.namespace = Some(ns.into().into());
        self
    }

    pub fn transport(&self) -> &Arc<dyn Transport> {
        &self.transport
    }

    pub fn topology(&self) -> &Topology {
        &self.topology
    }

    pub fn backend(&self) -> &'static str {
        self.transport.name()
    }

    /// Map a logical subject (`apex.signal.token.solana`) to its wire subject.
    pub fn subject(&self, logical: &str) -> String {
        match &self.namespace {
            Some(ns) => format!("{ns}.{logical}"),
            None => logical.to_owned(),
        }
    }

    /// Map a logical stream name (`APEX_SIGNALS`) to its wire name.
    pub fn stream(&self, logical: &str) -> String {
        match &self.namespace {
            Some(ns) => {
                let tag: String =
                    ns.chars().map(|c| if c.is_ascii_alphanumeric() { c.to_ascii_uppercase() } else { '_' }).collect();
                format!("{tag}_{logical}")
            }
            None => logical.to_owned(),
        }
    }

    /// Dead-letter subject for a wire subject.
    pub fn dlq_subject(&self, wire_subject: &str) -> String {
        let logical = match &self.namespace {
            Some(ns) => wire_subject.strip_prefix(&format!("{ns}.")).unwrap_or(wire_subject),
            None => wire_subject,
        };
        self.subject(&format!("apex.dlq.{logical}"))
    }

    pub async fn ensure_topology(&self) -> Result<()> {
        self.transport.ensure_topology(&self.topology).await
    }

    /// Publish an envelope to a wire subject (use [`Bus::subject`] to build it).
    /// Transient failures are retried with the same idempotency key, which the broker
    /// deduplicates, so a retry never stores the message twice.
    pub async fn publish<T: Message>(&self, subject: &str, env: &Envelope<T>) -> Result<PublishAck> {
        let body = self.codec.encode(env)?;
        let headers = vec![
            (HDR_CONTENT_TYPE.to_owned(), self.codec.content_type().to_owned()),
            (HDR_TRACEPARENT.to_owned(), env.trace.to_traceparent()),
            (HDR_KIND.to_owned(), env.kind.clone()),
            (HDR_PRODUCED_NS.to_owned(), env.produced_ns.to_string()),
        ];
        self.publish_bytes(subject, env.key.as_str(), headers, Bytes::from(body)).await
    }

    pub async fn publish_bytes(
        &self,
        subject: &str,
        msg_id: &str,
        headers: Vec<(String, String)>,
        payload: Bytes,
    ) -> Result<PublishAck> {
        let started = Instant::now();
        let mut attempt = 0u32;
        loop {
            let msg = OutboundMessage {
                subject: subject.to_owned(),
                msg_id: msg_id.to_owned(),
                headers: headers.clone(),
                payload: payload.clone(),
            };
            match self.transport.publish(msg).await {
                Ok(ack) => {
                    let outcome = if ack.duplicate { "duplicate" } else { "stored" };
                    metrics::counter!("apex_bus_publish_total", "subject" => subject.to_owned(), "outcome" => outcome)
                        .increment(1);
                    metrics::histogram!("apex_bus_publish_seconds", "subject" => subject.to_owned())
                        .record(started.elapsed().as_secs_f64());
                    return Ok(ack);
                }
                Err(e) if e.is_transient() && attempt < self.publish_retries => {
                    attempt += 1;
                    tracing::warn!(%subject, attempt, error = %e, "publish failed, retrying with the same idempotency key");
                    tokio::time::sleep(Duration::from_millis(25 << attempt)).await;
                }
                Err(e) => {
                    metrics::counter!("apex_bus_publish_total", "subject" => subject.to_owned(), "outcome" => "error")
                        .increment(1);
                    return Err(e);
                }
            }
        }
    }

    pub async fn subscribe<T: Message>(&self, spec: ConsumerSpec) -> Result<TypedSubscription<T>> {
        let inner = self.transport.subscribe(&spec).await?;
        Ok(TypedSubscription { inner, bus: self.clone(), _payload: PhantomData })
    }

    /// Copy a raw message to the dead-letter stream, recording why.
    pub async fn dead_letter(
        &self,
        subject: &str,
        entry_id: &str,
        headers: &[(String, String)],
        payload: Bytes,
        reason: &str,
    ) -> Result<PublishAck> {
        let mut h: Vec<(String, String)> =
            headers.iter().filter(|(k, _)| !k.eq_ignore_ascii_case(HDR_MSG_ID)).cloned().collect();
        h.push((HDR_DLQ_REASON.to_owned(), reason.chars().take(512).collect()));
        h.push((HDR_DLQ_SUBJECT.to_owned(), subject.to_owned()));
        let key = IdempotencyKey::from_parts(&["dlq", subject, entry_id]);
        metrics::counter!("apex_bus_dead_letter_total", "subject" => subject.to_owned()).increment(1);
        self.publish_bytes(&self.dlq_subject(subject), key.as_str(), h, payload).await
    }
}

/// A received, decoded envelope plus the handle to settle it.
pub struct Received<T> {
    pub envelope: Envelope<T>,
    pub subject: String,
    /// Delivery attempt, starting at 1.
    pub delivered: u32,
    pub stream_sequence: u64,
    pub entry_id: String,
    headers: Vec<(String, String)>,
    raw: Bytes,
    acker: Box<dyn Acker>,
    bus: Bus,
}

impl<T> Received<T> {
    pub fn is_redelivery(&self) -> bool {
        self.delivered > 1
    }

    pub async fn ack(&self) -> Result<()> {
        self.acker.ack().await
    }

    pub async fn nak(&self, delay: Option<Duration>) -> Result<()> {
        self.acker.nak(delay).await
    }

    pub async fn in_progress(&self) -> Result<()> {
        self.acker.in_progress().await
    }

    pub async fn term(&self) -> Result<()> {
        self.acker.term().await
    }

    /// Move to the dead-letter stream and stop redelivery.
    pub async fn dead_letter(&self, reason: &str) -> Result<()> {
        self.bus.dead_letter(&self.subject, &self.entry_id, &self.headers, self.raw.clone(), reason).await?;
        self.acker.term().await
    }
}

pub struct TypedSubscription<T> {
    inner: Box<dyn Subscription>,
    bus: Bus,
    _payload: PhantomData<fn() -> T>,
}

impl<T: Message> TypedSubscription<T> {
    /// Next envelope of type `T`. Messages of another kind are acked and skipped;
    /// messages that claim to be `T` but do not decode are dead-lettered.
    pub async fn next(&mut self) -> Option<Result<Received<T>>> {
        loop {
            let d = match self.inner.next().await? {
                Ok(d) => d,
                Err(e) => return Some(Err(e)),
            };
            if let Some(kind) = header(&d.headers, HDR_KIND) {
                if kind != T::KIND {
                    metrics::counter!("apex_bus_skipped_total", "subject" => d.subject.clone(), "reason" => "kind")
                        .increment(1);
                    if let Err(e) = d.acker.ack().await {
                        return Some(Err(e));
                    }
                    continue;
                }
            }
            match decode_body::<Envelope<T>>(&d.headers, &d.payload) {
                Ok(envelope) if envelope.kind == T::KIND => {
                    let attempt = if d.delivered > 1 { "redelivery" } else { "first" };
                    metrics::counter!("apex_bus_receive_total", "subject" => d.subject.clone(), "attempt" => attempt)
                        .increment(1);
                    metrics::histogram!("apex_bus_e2e_seconds", "subject" => d.subject.clone())
                        .record(nanos_since(envelope.produced_ns) as f64 / 1e9);
                    return Some(Ok(Received {
                        envelope,
                        subject: d.subject,
                        delivered: d.delivered,
                        stream_sequence: d.stream_sequence,
                        entry_id: d.entry_id,
                        headers: d.headers,
                        raw: d.payload,
                        acker: d.acker,
                        bus: self.bus.clone(),
                    }));
                }
                Ok(other_kind) => {
                    tracing::debug!(kind = %other_kind.kind, expected = T::KIND, "skipping message of another kind");
                    if let Err(e) = d.acker.ack().await {
                        return Some(Err(e));
                    }
                }
                Err(e) => {
                    let reason = format!("decode as {}: {e}", T::KIND);
                    tracing::warn!(subject = %d.subject, %reason, "dead-lettering poison message");
                    if let Err(err) = self.bus.dead_letter(&d.subject, &d.entry_id, &d.headers, d.payload.clone(), &reason).await {
                        // Leave it pending: it will be redelivered and dead-lettered later.
                        return Some(Err(err));
                    }
                    if let Err(err) = d.acker.term().await {
                        return Some(Err(err));
                    }
                }
            }
        }
    }
}

/// A raw subscription for tooling (DLQ inspection, replay, dashboards).
pub struct RawSubscription(pub Box<dyn Subscription>);

impl RawSubscription {
    pub async fn next(&mut self) -> Option<Result<crate::transport::Delivery>> {
        self.0.next().await
    }
}

impl Bus {
    pub async fn subscribe_raw(&self, spec: ConsumerSpec) -> Result<RawSubscription> {
        Ok(RawSubscription(self.transport.subscribe(&spec).await?))
    }
}

impl std::fmt::Debug for Bus {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("Bus").field("backend", &self.transport.name()).field("namespace", &self.namespace).finish()
    }
}

#[allow(dead_code)]
fn _assert_send<T: Message>() {
    fn is_send<X: Send>() {}
    is_send::<TypedSubscription<T>>();
    is_send::<Received<T>>();
    let _ = BusError::Closed;
}
