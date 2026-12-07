//! Redis Streams backend (fallback when NATS is unavailable).
//!
//! Mapping from JetStream concepts:
//!
//! | JetStream            | Redis Streams                                              |
//! |----------------------|------------------------------------------------------------|
//! | stream               | one Redis stream per concrete subject + a subject registry |
//! | `Nats-Msg-Id` dedup  | Lua: `GET dedup-key` / `XADD` / `SET dedup-key PX window`  |
//! | `max_age`            | `XADD MINID ~ <now - max_age>`                             |
//! | per-subject limit    | `XADD MAXLEN = <n>`                                        |
//! | durable consumer     | consumer group                                             |
//! | ack / term           | `XACK`                                                     |
//! | ack_wait redelivery  | `XAUTOCLAIM min-idle = ack_wait`                           |
//! | nak(delay)           | `XCLAIM IDLE (ack_wait - delay) JUSTID`                    |
//! | in progress          | `XCLAIM JUSTID` (resets idle time)                         |
//! | delivery count       | `XPENDING` (incremented by every claim)                    |
//!
//! Wildcard filters are resolved against the subject registry, refreshed every
//! second. Consumer groups start at the subscription's creation time for
//! `DeliverPolicy::New`, so a subject first published between two refreshes still
//! delivers everything published after the subscription began.
//!
//! Not enforced on Redis: a stream's `max_bytes` (Redis has no byte cap per stream).
//! All keys share one hash tag, so every multi-key command is cluster-safe.

use crate::codec::HDR_MSG_ID;
use crate::error::{BusError, Result};
use crate::subject;
use crate::topology::{StreamSpec, Topology};
use crate::transport::{Acker, ConsumerSpec, DeliverPolicy, Delivery, OutboundMessage, PublishAck, Subscription, Transport};
use apex_core::time::unix_millis;
use async_trait::async_trait;
use bytes::Bytes;
use parking_lot::RwLock;
use redis::aio::{ConnectionManager, ConnectionManagerConfig};
use redis::Value;
use std::collections::{HashMap, HashSet, VecDeque};
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::Arc;
use std::time::{Duration, Instant};

pub const PUBLISH_LUA: &str = include_str!("../../../../configs/bus/redis_publish.lua");
const DEFAULT_DUP_WINDOW_MS: u64 = 120_000;
const REGISTRY_REFRESH: Duration = Duration::from_secs(1);
const READ_BATCH: usize = 64;

fn t<E: std::fmt::Display>(e: E) -> BusError {
    BusError::Transport(e.to_string())
}

#[derive(Clone)]
pub struct RedisTransport {
    client: redis::Client,
    conn: ConnectionManager,
    prefix: Arc<str>,
    topology: Arc<RwLock<Option<Topology>>>,
    script: Arc<redis::Script>,
    block_ms: u64,
}

impl RedisTransport {
    /// `prefix` namespaces every key; it is wrapped in a hash tag (`{prefix}`).
    pub async fn connect(url: &str, prefix: &str) -> Result<Self> {
        let client = redis::Client::open(url).map_err(t)?;
        let cfg = ConnectionManagerConfig::new()
            .set_connection_timeout(Some(Duration::from_secs(3)))
            .set_response_timeout(Some(Duration::from_secs(5)));
        let conn = client.get_connection_manager_with_config(cfg).await.map_err(t)?;
        Ok(Self {
            client,
            conn,
            prefix: format!("{{{prefix}}}").into(),
            topology: Arc::new(RwLock::new(None)),
            script: Arc::new(redis::Script::new(PUBLISH_LUA)),
            block_ms: 200,
        })
    }

    fn stream_key(&self, subject: &str) -> String {
        format!("{}:st:{subject}", self.prefix)
    }
    fn dedup_key(&self, stream: &str, msg_id: &str) -> String {
        format!("{}:dd:{stream}:{msg_id}", self.prefix)
    }
    fn registry_key(&self, stream: &str) -> String {
        format!("{}:subj:{stream}", self.prefix)
    }

    fn stream_spec(&self, name: &str) -> Result<StreamSpec> {
        self.topology
            .read()
            .as_ref()
            .and_then(|t| t.stream(name).cloned())
            .ok_or_else(|| BusError::Config(format!("stream {name} does not exist (ensure_topology not called?)")))
    }

    fn trim_rule(spec: &StreamSpec) -> String {
        if spec.max_msgs_per_subject > 0 {
            format!("MAXLEN:=:{}", spec.max_msgs_per_subject)
        } else if spec.max_age_secs > 0 {
            format!("MINID:~:{}", unix_millis().saturating_sub(spec.max_age_secs * 1000))
        } else {
            "0".to_owned()
        }
    }

    async fn subjects_of(&self, stream: &str) -> Result<Vec<String>> {
        let mut conn = self.conn.clone();
        redis::cmd("SMEMBERS").arg(self.registry_key(stream)).query_async(&mut conn).await.map_err(t)
    }
}

#[async_trait]
impl Transport for RedisTransport {
    fn name(&self) -> &'static str {
        "redis"
    }

    async fn ensure_topology(&self, topology: &Topology) -> Result<()> {
        topology.validate()?;
        let mut conn = self.conn.clone();
        let _: String = redis::cmd("PING").query_async(&mut conn).await.map_err(t)?;
        *self.topology.write() = Some(topology.clone());
        Ok(())
    }

    async fn publish(&self, msg: OutboundMessage) -> Result<PublishAck> {
        subject::validate_publish(&msg.subject)?;
        let spec = self
            .topology
            .read()
            .as_ref()
            .and_then(|t| t.stream_for(&msg.subject).cloned())
            .ok_or_else(|| BusError::NoStream(msg.subject.clone()))?;
        let dedup_ms = if spec.duplicate_window_secs == 0 { DEFAULT_DUP_WINDOW_MS } else { spec.duplicate_window_secs * 1000 };
        let headers: Vec<(&str, &str)> = msg
            .headers
            .iter()
            .filter(|(k, _)| !k.eq_ignore_ascii_case(HDR_MSG_ID))
            .map(|(k, v)| (k.as_str(), v.as_str()))
            .chain(std::iter::once((HDR_MSG_ID, msg.msg_id.as_str())))
            .collect();
        let headers_json = serde_json::to_string(&headers).map_err(|e| BusError::Encode(e.to_string()))?;
        let mut conn = self.conn.clone();
        let (id, duplicate): (String, i64) = self
            .script
            .key(self.stream_key(&msg.subject))
            .key(self.dedup_key(&spec.name, &msg.msg_id))
            .key(self.registry_key(&spec.name))
            .arg(dedup_ms)
            .arg(Self::trim_rule(&spec))
            .arg(&msg.subject)
            .arg("s")
            .arg(&msg.subject)
            .arg("p")
            .arg(msg.payload.as_ref())
            .arg("h")
            .arg(headers_json)
            .invoke_async(&mut conn)
            .await
            .map_err(t)?;
        Ok(PublishAck { stream: spec.name, sequence: id_millis(&id), duplicate: duplicate == 1 })
    }

    async fn subscribe(&self, spec: &ConsumerSpec) -> Result<Box<dyn Subscription>> {
        let stream = self.stream_spec(&spec.stream)?;
        for f in &spec.filter_subjects {
            subject::validate_filter(f)?;
        }
        let filters = if spec.filter_subjects.is_empty() { stream.subjects.clone() } else { spec.filter_subjects.clone() };
        let (group, ephemeral) = match &spec.durable {
            Some(d) if !d.is_empty() => (d.clone(), false),
            _ => (format!("_eph_{:016x}", fastrand::u64(..)), true),
        };
        let cfg = ConnectionManagerConfig::new()
            .set_connection_timeout(Some(Duration::from_secs(3)))
            .set_response_timeout(Some(Duration::from_millis(self.block_ms + 5_000)));
        let blocking = self.client.get_connection_manager_with_config(cfg).await.map_err(t)?;
        // `New`: subjects that exist now start at `$` (the server's own "after now");
        // subjects discovered later start at `0`, because the registry is updated in
        // the same script call as XADD, so a subject absent at subscribe time has no
        // entries from before the subscription. Using a client clock here would drop
        // messages published within the same millisecond.
        let (initial_start, later_start) = match spec.deliver_policy {
            DeliverPolicy::All => ("0", "0"),
            DeliverPolicy::New => ("$", "0"),
        };
        let ack_wait_ms = spec.ack_wait.as_millis().max(1) as u64;
        let batch = (spec.batch.max(1) as usize).min(spec.max_ack_pending.max(1) as usize);
        let keys = Arc::new(parking_lot::Mutex::new(Vec::new()));
        let mut reader = RedisReader {
            transport: self.clone(),
            blocking,
            stream: stream.name.clone(),
            group: group.clone(),
            consumer: spec.instance.clone(),
            filters,
            start_id: initial_start.to_owned(),
            later_start_id: later_start.to_owned(),
            batch,
            ack_wait_ms,
            max_deliver: spec.max_deliver,
            max_ack_pending: spec.max_ack_pending.max(1) as usize,
            outstanding: Arc::new(AtomicUsize::new(0)),
            keys: Vec::new(),
            shared_keys: keys.clone(),
            key_subject: HashMap::new(),
            known: HashSet::new(),
            buffer: VecDeque::new(),
            last_refresh: None,
            last_reclaim: Instant::now(),
            reclaim_every: Duration::from_millis((ack_wait_ms / 4).clamp(50, 1_000)),
        };
        // Create the groups before returning, so messages published right after
        // `subscribe` returns are captured.
        reader.refresh().await?;
        reader.start_id = reader.later_start_id.clone();
        let (tx, rx) = tokio::sync::mpsc::channel(batch);
        let task = tokio::spawn(reader.run(tx));
        Ok(Box::new(RedisSubscription {
            rx,
            task,
            cleanup: ephemeral.then(|| (self.conn.clone(), keys, group)),
        }))
    }

    async fn delete_consumer(&self, stream: &str, durable: &str) -> Result<()> {
        let mut conn = self.conn.clone();
        for subj in self.subjects_of(stream).await? {
            let r: redis::RedisResult<Value> =
                redis::cmd("XGROUP").arg("DESTROY").arg(self.stream_key(&subj)).arg(durable).query_async(&mut conn).await;
            if let Err(e) = r {
                if !e.to_string().contains("no such key") {
                    return Err(t(e));
                }
            }
        }
        Ok(())
    }

    async fn delete_stream(&self, stream: &str) -> Result<()> {
        // Dedup keys are left to expire on their own (they carry a TTL).
        let mut conn = self.conn.clone();
        let mut keys: Vec<String> = self.subjects_of(stream).await?.iter().map(|s| self.stream_key(s)).collect();
        keys.push(self.registry_key(stream));
        let _: i64 = redis::cmd("DEL").arg(&keys).query_async(&mut conn).await.map_err(t)?;
        Ok(())
    }
}

/// Millisecond part of a stream entry id (`<ms>-<seq>`).
fn id_millis(id: &str) -> u64 {
    id.split('-').next().and_then(|ms| ms.parse().ok()).unwrap_or(0)
}

fn v_str(v: &Value) -> Option<String> {
    match v {
        Value::BulkString(b) => String::from_utf8(b.clone()).ok(),
        Value::SimpleString(s) => Some(s.clone()),
        Value::Okay => Some("OK".into()),
        Value::Int(i) => Some(i.to_string()),
        _ => None,
    }
}

fn v_bytes(v: &Value) -> Option<Vec<u8>> {
    match v {
        Value::BulkString(b) => Some(b.clone()),
        Value::SimpleString(s) => Some(s.as_bytes().to_vec()),
        _ => None,
    }
}

fn v_arr(v: &Value) -> Option<&[Value]> {
    match v {
        Value::Array(a) | Value::Set(a) => Some(a),
        _ => None,
    }
}

fn v_int(v: &Value) -> Option<i64> {
    match v {
        Value::Int(i) => Some(*i),
        other => v_str(other)?.parse().ok(),
    }
}

/// Parse `[id, [field, value, ...]]`; `None` fields mean the entry was deleted.
fn parse_entry(v: &Value) -> Option<(String, Option<HashMap<String, Vec<u8>>>)> {
    let parts = v_arr(v)?;
    let id = v_str(parts.first()?)?;
    let fields = match parts.get(1) {
        Some(Value::Nil) | None => None,
        Some(f) => {
            let kv = v_arr(f)?;
            let mut map = HashMap::with_capacity(kv.len() / 2);
            for pair in kv.chunks(2) {
                if let [k, val] = pair {
                    map.insert(v_str(k)?, v_bytes(val)?);
                }
            }
            Some(map)
        }
    };
    Some((id, fields))
}

/// Owns the blocking connection and runs in its own task, so a caller dropping a
/// `next()` future (select!, timeout) can never lose an in-flight XREADGROUP reply.
struct RedisReader {
    transport: RedisTransport,
    blocking: ConnectionManager,
    stream: String,
    group: String,
    consumer: String,
    filters: Vec<String>,
    /// Group start position for subjects found by the next refresh.
    start_id: String,
    later_start_id: String,
    batch: usize,
    ack_wait_ms: u64,
    max_deliver: Option<u32>,
    max_ack_pending: usize,
    outstanding: Arc<AtomicUsize>,
    keys: Vec<String>,
    shared_keys: Arc<parking_lot::Mutex<Vec<String>>>,
    key_subject: HashMap<String, String>,
    known: HashSet<String>,
    buffer: VecDeque<Delivery>,
    last_refresh: Option<Instant>,
    last_reclaim: Instant,
    reclaim_every: Duration,
}

impl RedisReader {
    async fn run(mut self, tx: tokio::sync::mpsc::Sender<Result<Delivery>>) {
        loop {
            while let Some(d) = self.buffer.pop_front() {
                if tx.send(Ok(d)).await.is_err() {
                    return;
                }
            }
            if let Err(e) = self.step(&tx).await {
                metrics::counter!("apex_bus_transport_errors_total", "backend" => "redis").increment(1);
                if tx.send(Err(e)).await.is_err() {
                    return;
                }
                tokio::time::sleep(Duration::from_millis(100)).await;
            }
        }
    }

    async fn step(&mut self, tx: &tokio::sync::mpsc::Sender<Result<Delivery>>) -> Result<()> {
        if self.last_refresh.is_none_or(|t| t.elapsed() >= REGISTRY_REFRESH) {
            self.refresh().await?;
        }
        if self.last_reclaim.elapsed() >= self.reclaim_every {
            self.reclaim().await?;
            if !self.buffer.is_empty() {
                return Ok(());
            }
        }
        // Backpressure: wait for room in the channel before taking more work.
        let room = match tx.reserve().await {
            Ok(permit) => {
                drop(permit);
                tx.capacity().max(1)
            }
            Err(_) => return Ok(()), // receiver gone; run() exits on the next send
        };
        self.read_new(room).await
    }

    /// Create consumer groups for subjects that appeared since the last refresh.
    async fn refresh(&mut self) -> Result<()> {
        self.last_refresh = Some(Instant::now());
        let mut subjects = self.transport.subjects_of(&self.stream).await?;
        // Concrete filters get a group even before their first publish (MKSTREAM).
        subjects.extend(self.filters.iter().filter(|f| !f.contains('*') && !f.ends_with('>')).cloned());
        let mut conn = self.transport.conn.clone();
        for subj in subjects {
            if self.known.contains(&subj) || !self.filters.iter().any(|f| subject::matches(f, &subj)) {
                continue;
            }
            let key = self.transport.stream_key(&subj);
            let r: redis::RedisResult<Value> = redis::cmd("XGROUP")
                .arg("CREATE")
                .arg(&key)
                .arg(&self.group)
                .arg(&self.start_id)
                .arg("MKSTREAM")
                .query_async(&mut conn)
                .await;
            match r {
                Ok(_) => {}
                Err(e) if e.to_string().contains("BUSYGROUP") => {}
                Err(e) => return Err(t(e)),
            }
            self.known.insert(subj.clone());
            self.key_subject.insert(key.clone(), subj);
            self.keys.push(key);
        }
        *self.shared_keys.lock() = self.keys.clone();
        Ok(())
    }

    fn delivery(&self, key: &str, id: String, fields: HashMap<String, Vec<u8>>, delivered: u32) -> Delivery {
        let subject = fields
            .get("s")
            .and_then(|s| String::from_utf8(s.clone()).ok())
            .unwrap_or_else(|| self.key_subject.get(key).cloned().unwrap_or_default());
        let headers: Vec<(String, String)> =
            fields.get("h").and_then(|h| serde_json::from_slice(h).ok()).unwrap_or_default();
        let payload = Bytes::from(fields.get("p").cloned().unwrap_or_default());
        self.outstanding.fetch_add(1, Ordering::AcqRel);
        Delivery {
            subject,
            headers,
            payload,
            stream_sequence: id_millis(&id),
            entry_id: id.clone(),
            delivered,
            acker: Box::new(RedisAcker {
                conn: self.transport.conn.clone(),
                key: key.to_owned(),
                group: self.group.clone(),
                consumer: self.consumer.clone(),
                id,
                ack_wait_ms: self.ack_wait_ms,
                outstanding: self.outstanding.clone(),
                released: AtomicBool::new(false),
            }),
        }
    }

    /// Take over entries idle longer than `ack_wait` (crashed consumer, nak, timeout).
    async fn reclaim(&mut self) -> Result<()> {
        self.last_reclaim = Instant::now();
        let mut conn = self.transport.conn.clone();
        for key in self.keys.clone() {
            let v: Value = redis::cmd("XAUTOCLAIM")
                .arg(&key)
                .arg(&self.group)
                .arg(&self.consumer)
                .arg(self.ack_wait_ms)
                .arg("0-0")
                .arg("COUNT")
                .arg(READ_BATCH)
                .query_async(&mut conn)
                .await
                .map_err(t)?;
            let Some(entries) = v_arr(&v).and_then(|p| p.get(1)).and_then(v_arr) else { continue };
            for e in entries {
                let Some((id, fields)) = parse_entry(e) else { continue };
                let Some(fields) = fields else {
                    let _: redis::RedisResult<Value> =
                        redis::cmd("XACK").arg(&key).arg(&self.group).arg(&id).query_async(&mut conn).await;
                    continue;
                };
                let pending: Value = redis::cmd("XPENDING")
                    .arg(&key)
                    .arg(&self.group)
                    .arg(&id)
                    .arg(&id)
                    .arg(1)
                    .query_async(&mut conn)
                    .await
                    .map_err(t)?;
                let count = v_arr(&pending)
                    .and_then(|rows| rows.first())
                    .and_then(v_arr)
                    .and_then(|row| row.get(3))
                    .and_then(v_int)
                    .unwrap_or(1)
                    .max(1) as u32;
                if self.max_deliver.is_some_and(|max| count > max) {
                    let _: Value =
                        redis::cmd("XACK").arg(&key).arg(&self.group).arg(&id).query_async(&mut conn).await.map_err(t)?;
                    metrics::counter!("apex_bus_max_deliver_exceeded_total", "backend" => "redis").increment(1);
                    continue;
                }
                let d = self.delivery(&key, id, fields, count);
                self.buffer.push_back(d);
            }
        }
        Ok(())
    }

    async fn read_new(&mut self, room: usize) -> Result<()> {
        if self.keys.is_empty() {
            tokio::time::sleep(Duration::from_millis(self.transport.block_ms)).await;
            return Ok(());
        }
        let budget = self.max_ack_pending.saturating_sub(self.outstanding.load(Ordering::Acquire)).min(room);
        if budget == 0 {
            tokio::time::sleep(Duration::from_millis(5)).await;
            return Ok(());
        }
        let mut cmd = redis::cmd("XREADGROUP");
        cmd.arg("GROUP")
            .arg(&self.group)
            .arg(&self.consumer)
            .arg("COUNT")
            .arg(budget.min(self.batch))
            .arg("BLOCK")
            .arg(self.transport.block_ms)
            .arg("STREAMS");
        for k in &self.keys {
            cmd.arg(k);
        }
        for _ in &self.keys {
            cmd.arg(">");
        }
        let v: Value = match cmd.query_async(&mut self.blocking).await {
            Ok(v) => v,
            Err(e) if e.to_string().contains("NOGROUP") => {
                // A stream key or group vanished (deleted / flushed): rebuild the groups.
                self.known.clear();
                self.keys.clear();
                self.key_subject.clear();
                return self.refresh().await;
            }
            Err(e) => return Err(t(e)),
        };
        let streams: Vec<(String, Vec<Value>)> = match &v {
            Value::Nil => return Ok(()),
            Value::Map(m) => m.iter().filter_map(|(k, e)| Some((v_str(k)?, v_arr(e)?.to_vec()))).collect(),
            other => v_arr(other)
                .unwrap_or_default()
                .iter()
                .filter_map(|s| {
                    let parts = v_arr(s)?;
                    Some((v_str(parts.first()?)?, v_arr(parts.get(1)?)?.to_vec()))
                })
                .collect(),
        };
        for (key, entries) in streams {
            for e in &entries {
                if let Some((id, Some(fields))) = parse_entry(e) {
                    let d = self.delivery(&key, id, fields, 1);
                    self.buffer.push_back(d);
                }
            }
        }
        Ok(())
    }
}

struct RedisSubscription {
    rx: tokio::sync::mpsc::Receiver<Result<Delivery>>,
    task: tokio::task::JoinHandle<()>,
    /// Ephemeral groups are destroyed when the subscription is dropped.
    cleanup: Option<(ConnectionManager, Arc<parking_lot::Mutex<Vec<String>>>, String)>,
}

#[async_trait]
impl Subscription for RedisSubscription {
    async fn next(&mut self) -> Option<Result<Delivery>> {
        self.rx.recv().await
    }
}

impl Drop for RedisSubscription {
    fn drop(&mut self) {
        self.task.abort();
        let Some((mut conn, keys, group)) = self.cleanup.take() else { return };
        let Ok(handle) = tokio::runtime::Handle::try_current() else { return };
        let keys = keys.lock().clone();
        handle.spawn(async move {
            for k in keys {
                let _: redis::RedisResult<Value> =
                    redis::cmd("XGROUP").arg("DESTROY").arg(&k).arg(&group).query_async(&mut conn).await;
            }
        });
    }
}

struct RedisAcker {
    conn: ConnectionManager,
    key: String,
    group: String,
    consumer: String,
    id: String,
    ack_wait_ms: u64,
    outstanding: Arc<AtomicUsize>,
    released: AtomicBool,
}

impl RedisAcker {
    fn release(&self) {
        if !self.released.swap(true, Ordering::AcqRel) {
            self.outstanding.fetch_sub(1, Ordering::AcqRel);
        }
    }

    async fn claim(&self, idle_ms: u64) -> Result<()> {
        let mut conn = self.conn.clone();
        let _: Value = redis::cmd("XCLAIM")
            .arg(&self.key)
            .arg(&self.group)
            .arg(&self.consumer)
            .arg(0)
            .arg(&self.id)
            .arg("IDLE")
            .arg(idle_ms)
            .arg("JUSTID")
            .query_async(&mut conn)
            .await
            .map_err(t)?;
        Ok(())
    }
}

#[async_trait]
impl Acker for RedisAcker {
    async fn ack(&self) -> Result<()> {
        let mut conn = self.conn.clone();
        let _: Value = redis::cmd("XACK").arg(&self.key).arg(&self.group).arg(&self.id).query_async(&mut conn).await.map_err(t)?;
        self.release();
        Ok(())
    }

    async fn nak(&self, delay: Option<Duration>) -> Result<()> {
        let delay_ms = delay.map(|d| d.as_millis() as u64).unwrap_or(0);
        // Becomes reclaimable once idle reaches ack_wait, i.e. after `delay`.
        self.claim(self.ack_wait_ms.saturating_sub(delay_ms)).await?;
        self.release();
        Ok(())
    }

    async fn in_progress(&self) -> Result<()> {
        self.claim(0).await
    }

    async fn term(&self) -> Result<()> {
        self.ack().await
    }
}

impl Drop for RedisAcker {
    fn drop(&mut self) {
        // A dropped, unacked delivery stays pending in Redis and is reclaimed after
        // ack_wait; it no longer counts against this subscriber's budget.
        self.release();
    }
}
