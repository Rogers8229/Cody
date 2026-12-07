//! In-memory backend with JetStream semantics: per-stream sequence numbers, durable
//! consumer cursors, pending lists with ack deadlines, a duplicate window, age and
//! size limits. Used by tests and single-process paper runs; state dies with the
//! process.

use crate::error::{BusError, Result};
use crate::subject;
use crate::topology::{StreamSpec, Topology};
use crate::transport::{Acker, ConsumerSpec, DeliverPolicy, Delivery, OutboundMessage, PublishAck, Subscription, Transport};
use async_trait::async_trait;
use bytes::Bytes;
use parking_lot::Mutex;
use std::collections::{BTreeMap, HashMap, VecDeque};
use std::sync::Arc;
use std::time::{Duration, Instant};
use tokio::sync::Notify;

/// JetStream's default duplicate window, used when a stream sets 0.
const DEFAULT_DUP_WINDOW: Duration = Duration::from_secs(120);

#[derive(Clone, Default)]
pub struct MemoryTransport {
    shared: Arc<Shared>,
}

#[derive(Default)]
struct Shared {
    state: Mutex<State>,
    notify: Notify,
}

#[derive(Default)]
struct State {
    topology: Option<Topology>,
    streams: HashMap<String, MemStream>,
    ephemeral_seq: u64,
}

struct Stored {
    subject: String,
    headers: Vec<(String, String)>,
    payload: Bytes,
    at: Instant,
}

struct Pending {
    deliveries: u32,
    deadline: Instant,
}

struct MemConsumer {
    spec: ConsumerSpec,
    /// Next stream sequence to consider for first delivery.
    cursor: u64,
    pending: BTreeMap<u64, Pending>,
}

struct MemStream {
    spec: StreamSpec,
    msgs: BTreeMap<u64, Stored>,
    next_seq: u64,
    bytes: usize,
    dedup: HashMap<String, (u64, Instant)>,
    /// Dedup keys in insertion order, so expiry is pruned from the front in O(1).
    dedup_order: VecDeque<(String, Instant)>,
    consumers: HashMap<String, MemConsumer>,
}

impl MemStream {
    fn new(spec: StreamSpec) -> Self {
        Self {
            spec,
            msgs: BTreeMap::new(),
            next_seq: 1,
            bytes: 0,
            dedup: HashMap::new(),
            dedup_order: VecDeque::new(),
            consumers: HashMap::new(),
        }
    }

    fn dup_window(&self) -> Duration {
        if self.spec.duplicate_window_secs == 0 {
            DEFAULT_DUP_WINDOW
        } else {
            Duration::from_secs(self.spec.duplicate_window_secs)
        }
    }

    fn remove(&mut self, seq: u64) {
        if let Some(m) = self.msgs.remove(&seq) {
            self.bytes -= m.payload.len();
        }
    }

    fn prune(&mut self, now: Instant) {
        if self.spec.max_age_secs > 0 {
            let max_age = Duration::from_secs(self.spec.max_age_secs);
            while let Some((&seq, m)) = self.msgs.first_key_value() {
                if now.duration_since(m.at) < max_age {
                    break;
                }
                self.remove(seq);
            }
        }
        if self.spec.max_bytes > 0 {
            while self.bytes > self.spec.max_bytes as usize {
                match self.msgs.first_key_value() {
                    Some((&seq, _)) => self.remove(seq),
                    None => break,
                }
            }
        }
        let window = self.dup_window();
        while let Some((key, at)) = self.dedup_order.front() {
            if now.duration_since(*at) < window {
                break;
            }
            if self.dedup.get(key).is_some_and(|(_, t)| t == at) {
                self.dedup.remove(key);
            }
            self.dedup_order.pop_front();
        }
    }
}

impl MemoryTransport {
    pub fn new() -> Self {
        Self::default()
    }
}

#[async_trait]
impl Transport for MemoryTransport {
    fn name(&self) -> &'static str {
        "memory"
    }

    async fn ensure_topology(&self, topology: &Topology) -> Result<()> {
        topology.validate()?;
        let mut st = self.shared.state.lock();
        for spec in &topology.streams {
            match st.streams.get_mut(&spec.name) {
                Some(s) => s.spec = spec.clone(),
                None => {
                    st.streams.insert(spec.name.clone(), MemStream::new(spec.clone()));
                }
            }
        }
        st.topology = Some(topology.clone());
        Ok(())
    }

    async fn publish(&self, msg: OutboundMessage) -> Result<PublishAck> {
        subject::validate_publish(&msg.subject)?;
        let ack = {
            let mut st = self.shared.state.lock();
            let stream_name = st
                .topology
                .as_ref()
                .and_then(|t| t.stream_for(&msg.subject))
                .map(|s| s.name.clone())
                .ok_or_else(|| BusError::NoStream(msg.subject.clone()))?;
            let stream = st.streams.get_mut(&stream_name).ok_or_else(|| BusError::NoStream(msg.subject.clone()))?;
            let now = Instant::now();
            stream.prune(now);
            if let Some((seq, _)) = stream.dedup.get(&msg.msg_id) {
                // still inside the window: prune() just evicted everything older
                return Ok(PublishAck { stream: stream_name, sequence: *seq, duplicate: true });
            }
            let seq = stream.next_seq;
            stream.next_seq += 1;
            stream.bytes += msg.payload.len();
            stream.dedup.insert(msg.msg_id.clone(), (seq, now));
            stream.dedup_order.push_back((msg.msg_id.clone(), now));
            let subject = msg.subject.clone();
            stream.msgs.insert(seq, Stored { subject: msg.subject, headers: msg.headers, payload: msg.payload, at: now });
            if stream.spec.max_msgs_per_subject > 0 {
                let limit = stream.spec.max_msgs_per_subject as usize;
                let same: Vec<u64> = stream.msgs.iter().filter(|(_, m)| m.subject == subject).map(|(s, _)| *s).collect();
                if same.len() > limit {
                    for s in &same[..same.len() - limit] {
                        stream.remove(*s);
                    }
                }
            }
            if stream.spec.max_bytes > 0 && stream.bytes > stream.spec.max_bytes as usize {
                stream.prune(now);
            }
            PublishAck { stream: stream_name, sequence: seq, duplicate: false }
        };
        self.shared.notify.notify_waiters();
        Ok(ack)
    }

    async fn subscribe(&self, spec: &ConsumerSpec) -> Result<Box<dyn Subscription>> {
        for f in &spec.filter_subjects {
            subject::validate_filter(f)?;
        }
        let mut st = self.shared.state.lock();
        let name = match &spec.durable {
            Some(d) if !d.is_empty() => d.clone(),
            _ => {
                st.ephemeral_seq += 1;
                format!("_ephemeral_{}", st.ephemeral_seq)
            }
        };
        let stream = st
            .streams
            .get_mut(&spec.stream)
            .ok_or_else(|| BusError::Config(format!("stream {} does not exist", spec.stream)))?;
        let start = match spec.deliver_policy {
            DeliverPolicy::All => stream.msgs.first_key_value().map(|(s, _)| *s).unwrap_or(stream.next_seq),
            DeliverPolicy::New => stream.next_seq,
        };
        stream
            .consumers
            .entry(name.clone())
            .and_modify(|c| c.spec = spec.clone())
            .or_insert_with(|| MemConsumer { spec: spec.clone(), cursor: start, pending: BTreeMap::new() });
        Ok(Box::new(MemorySubscription {
            shared: self.shared.clone(),
            stream: spec.stream.clone(),
            consumer: name,
            ephemeral: spec.durable.as_deref().is_none_or(str::is_empty),
        }))
    }

    async fn delete_consumer(&self, stream: &str, durable: &str) -> Result<()> {
        let mut st = self.shared.state.lock();
        if let Some(s) = st.streams.get_mut(stream) {
            s.consumers.remove(durable);
        }
        Ok(())
    }

    async fn delete_stream(&self, stream: &str) -> Result<()> {
        self.shared.state.lock().streams.remove(stream);
        self.shared.notify.notify_waiters();
        Ok(())
    }
}

struct MemorySubscription {
    shared: Arc<Shared>,
    stream: String,
    consumer: String,
    ephemeral: bool,
}

enum Step {
    Deliver(Delivery),
    Wait(Option<Instant>),
    Closed,
}

impl MemorySubscription {
    fn step(&self) -> Step {
        let mut st = self.shared.state.lock();
        let now = Instant::now();
        let Some(stream) = st.streams.get_mut(&self.stream) else { return Step::Closed };
        stream.prune(now);
        let MemStream { msgs, consumers, .. } = stream;
        let Some(consumer) = consumers.get_mut(&self.consumer) else { return Step::Closed };
        let ack_wait = consumer.spec.ack_wait;
        let max_deliver = consumer.spec.max_deliver;

        // 1. Redeliveries that are due, lowest sequence first.
        loop {
            let due = consumer.pending.iter().find(|(_, p)| p.deadline <= now).map(|(s, _)| *s);
            let Some(seq) = due else { break };
            let Some(m) = msgs.get(&seq) else {
                consumer.pending.remove(&seq); // aged out of the stream
                continue;
            };
            let p = consumer.pending.get_mut(&seq).expect("present");
            if max_deliver.is_some_and(|max| p.deliveries >= max) {
                consumer.pending.remove(&seq);
                metrics::counter!("apex_bus_max_deliver_exceeded_total", "backend" => "memory").increment(1);
                continue;
            }
            p.deliveries += 1;
            p.deadline = now + ack_wait;
            return Step::Deliver(self.delivery(seq, m, p.deliveries));
        }

        // 2. First deliveries, in stream order, within the ack-pending budget.
        if consumer.pending.len() < consumer.spec.max_ack_pending as usize {
            let filters = &consumer.spec.filter_subjects;
            let mut found = None;
            for (&seq, m) in msgs.range(consumer.cursor..) {
                consumer.cursor = seq + 1;
                if filters.is_empty() || filters.iter().any(|f| subject::matches(f, &m.subject)) {
                    found = Some(seq);
                    break;
                }
            }
            if let Some(seq) = found {
                consumer.pending.insert(seq, Pending { deliveries: 1, deadline: now + ack_wait });
                return Step::Deliver(self.delivery(seq, &msgs[&seq], 1));
            }
        }
        Step::Wait(consumer.pending.values().map(|p| p.deadline).min())
    }

    fn delivery(&self, seq: u64, m: &Stored, delivered: u32) -> Delivery {
        Delivery {
            subject: m.subject.clone(),
            headers: m.headers.clone(),
            payload: m.payload.clone(),
            stream_sequence: seq,
            entry_id: seq.to_string(),
            delivered,
            acker: Box::new(MemAcker {
                shared: self.shared.clone(),
                stream: self.stream.clone(),
                consumer: self.consumer.clone(),
                seq,
            }),
        }
    }
}

#[async_trait]
impl Subscription for MemorySubscription {
    async fn next(&mut self) -> Option<Result<Delivery>> {
        loop {
            // Register for wake-ups before inspecting state so a publish between the
            // check and the wait cannot be missed.
            let notified = self.shared.notify.notified();
            tokio::pin!(notified);
            notified.as_mut().enable();
            match self.step() {
                Step::Deliver(d) => return Some(Ok(d)),
                Step::Closed => return None,
                Step::Wait(deadline) => {
                    let sleep_until = deadline.unwrap_or_else(|| Instant::now() + Duration::from_secs(3600));
                    tokio::select! {
                        _ = &mut notified => {}
                        _ = tokio::time::sleep_until(sleep_until.into()) => {}
                    }
                }
            }
        }
    }
}

impl Drop for MemorySubscription {
    fn drop(&mut self) {
        if self.ephemeral {
            let mut st = self.shared.state.lock();
            if let Some(s) = st.streams.get_mut(&self.stream) {
                s.consumers.remove(&self.consumer);
            }
        }
    }
}

struct MemAcker {
    shared: Arc<Shared>,
    stream: String,
    consumer: String,
    seq: u64,
}

impl MemAcker {
    fn with_pending(&self, f: impl FnOnce(&mut MemConsumer)) {
        {
            let mut st = self.shared.state.lock();
            if let Some(c) = st.streams.get_mut(&self.stream).and_then(|s| s.consumers.get_mut(&self.consumer)) {
                f(c);
            }
        }
        self.shared.notify.notify_waiters();
    }
}

#[async_trait]
impl Acker for MemAcker {
    async fn ack(&self) -> Result<()> {
        let seq = self.seq;
        self.with_pending(|c| {
            c.pending.remove(&seq);
        });
        Ok(())
    }

    async fn nak(&self, delay: Option<Duration>) -> Result<()> {
        let seq = self.seq;
        self.with_pending(|c| {
            if let Some(p) = c.pending.get_mut(&seq) {
                p.deadline = Instant::now() + delay.unwrap_or_default();
            }
        });
        Ok(())
    }

    async fn in_progress(&self) -> Result<()> {
        let seq = self.seq;
        self.with_pending(|c| {
            let wait = c.spec.ack_wait;
            if let Some(p) = c.pending.get_mut(&seq) {
                p.deadline = Instant::now() + wait;
            }
        });
        Ok(())
    }

    async fn term(&self) -> Result<()> {
        self.ack().await
    }
}
