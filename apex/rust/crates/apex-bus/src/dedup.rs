//! Consumer-side idempotency: make an at-least-once stream effectively-once for a
//! handler.
//!
//! A key moves through `free → in-flight (leased) → done`:
//!
//! * `claim` takes a lease. If the handler's process dies, the lease expires and a
//!   redelivery can claim the key again.
//! * `complete` marks the key done for a long TTL; redeliveries are then acked
//!   without running the handler.
//! * `release` drops the lease after a handler failure so a retry can run at once.
//!
//! A crash between the handler's side effect and `complete` still re-runs the
//! handler. Side effects that must never repeat (sending an order) need their own
//! idempotency at the destination too: the executor's `orders.order_id` UNIQUE
//! constraint and the same-nonce rule for re-signed transactions.

use crate::error::{BusError, Result};
use async_trait::async_trait;
use parking_lot::Mutex;
use redis::aio::ConnectionManager;
use std::collections::HashMap;
use std::future::Future;
use std::sync::Arc;
use std::time::{Duration, Instant};

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Claim {
    /// This caller holds the lease and should run the handler.
    Acquired,
    /// Another caller holds an unexpired lease; retry later.
    InFlight,
    /// Already processed.
    Done,
}

#[async_trait]
pub trait DedupStore: Send + Sync {
    async fn claim(&self, scope: &str, key: &str, lease: Duration) -> Result<Claim>;
    async fn complete(&self, scope: &str, key: &str, ttl: Duration) -> Result<()>;
    async fn release(&self, scope: &str, key: &str) -> Result<()>;
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum KeyState {
    InFlight,
    Done,
}

/// Process-local store (tests, single-process runs).
#[derive(Default, Clone)]
pub struct MemoryDedup {
    inner: Arc<Mutex<HashMap<String, (KeyState, Instant)>>>,
}

impl MemoryDedup {
    pub fn new() -> Self {
        Self::default()
    }

    fn full(scope: &str, key: &str) -> String {
        format!("{scope}\u{1f}{key}")
    }
}

#[async_trait]
impl DedupStore for MemoryDedup {
    async fn claim(&self, scope: &str, key: &str, lease: Duration) -> Result<Claim> {
        let now = Instant::now();
        let mut m = self.inner.lock();
        if m.len() > 100_000 {
            m.retain(|_, (_, exp)| *exp > now);
        }
        match m.get(&Self::full(scope, key)) {
            Some((KeyState::Done, exp)) if *exp > now => Ok(Claim::Done),
            Some((KeyState::InFlight, exp)) if *exp > now => Ok(Claim::InFlight),
            _ => {
                m.insert(Self::full(scope, key), (KeyState::InFlight, now + lease));
                Ok(Claim::Acquired)
            }
        }
    }

    async fn complete(&self, scope: &str, key: &str, ttl: Duration) -> Result<()> {
        self.inner.lock().insert(Self::full(scope, key), (KeyState::Done, Instant::now() + ttl));
        Ok(())
    }

    async fn release(&self, scope: &str, key: &str) -> Result<()> {
        let mut m = self.inner.lock();
        if matches!(m.get(&Self::full(scope, key)), Some((KeyState::InFlight, _))) {
            m.remove(&Self::full(scope, key));
        }
        Ok(())
    }
}

const CLAIM_LUA: &str = r#"
local v = redis.call('GET', KEYS[1])
if v == 'done' then return 2 end
if v then return 1 end
redis.call('SET', KEYS[1], 'inflight', 'PX', ARGV[1])
return 0
"#;

const RELEASE_LUA: &str = r#"
if redis.call('GET', KEYS[1]) == 'inflight' then return redis.call('DEL', KEYS[1]) end
return 0
"#;

/// Shared store for consumers running in several processes.
#[derive(Clone)]
pub struct RedisDedup {
    conn: ConnectionManager,
    prefix: String,
    claim: Arc<redis::Script>,
    release: Arc<redis::Script>,
}

impl RedisDedup {
    pub async fn connect(url: &str, prefix: &str) -> Result<Self> {
        let client = redis::Client::open(url).map_err(|e| BusError::Transport(e.to_string()))?;
        let conn = client.get_connection_manager().await.map_err(|e| BusError::Transport(e.to_string()))?;
        Ok(Self {
            conn,
            prefix: prefix.to_owned(),
            claim: Arc::new(redis::Script::new(CLAIM_LUA)),
            release: Arc::new(redis::Script::new(RELEASE_LUA)),
        })
    }

    fn key(&self, scope: &str, key: &str) -> String {
        format!("{}:done:{scope}:{key}", self.prefix)
    }
}

fn ms(d: Duration) -> u64 {
    d.as_millis().max(1) as u64
}

#[async_trait]
impl DedupStore for RedisDedup {
    async fn claim(&self, scope: &str, key: &str, lease: Duration) -> Result<Claim> {
        let mut conn = self.conn.clone();
        let r: i64 = self
            .claim
            .key(self.key(scope, key))
            .arg(ms(lease))
            .invoke_async(&mut conn)
            .await
            .map_err(|e| BusError::Transport(e.to_string()))?;
        Ok(match r {
            0 => Claim::Acquired,
            1 => Claim::InFlight,
            _ => Claim::Done,
        })
    }

    async fn complete(&self, scope: &str, key: &str, ttl: Duration) -> Result<()> {
        let mut conn = self.conn.clone();
        let _: () = redis::cmd("SET")
            .arg(self.key(scope, key))
            .arg("done")
            .arg("PX")
            .arg(ms(ttl))
            .query_async(&mut conn)
            .await
            .map_err(|e| BusError::Transport(e.to_string()))?;
        Ok(())
    }

    async fn release(&self, scope: &str, key: &str) -> Result<()> {
        let mut conn = self.conn.clone();
        let _: i64 = self
            .release
            .key(self.key(scope, key))
            .invoke_async(&mut conn)
            .await
            .map_err(|e| BusError::Transport(e.to_string()))?;
        Ok(())
    }
}

#[derive(Debug, PartialEq, Eq)]
pub enum Processed<T> {
    /// The handler ran and succeeded.
    Ran(T),
    /// Already processed earlier: ack and move on.
    Duplicate,
    /// Being processed elsewhere right now: nak with a delay.
    InFlight,
}

#[derive(Debug, thiserror::Error)]
pub enum ProcessError<E> {
    #[error("dedup store: {0}")]
    Store(#[from] BusError),
    #[error("handler: {0}")]
    Handler(E),
}

/// Run `handler` at most once per `(scope, key)` across redeliveries and processes.
pub async fn process_once<T, E, F, Fut>(
    store: &dyn DedupStore,
    scope: &str,
    key: &str,
    lease: Duration,
    done_ttl: Duration,
    handler: F,
) -> std::result::Result<Processed<T>, ProcessError<E>>
where
    F: FnOnce() -> Fut,
    Fut: Future<Output = std::result::Result<T, E>>,
{
    match store.claim(scope, key, lease).await? {
        Claim::Done => Ok(Processed::Duplicate),
        Claim::InFlight => Ok(Processed::InFlight),
        Claim::Acquired => match handler().await {
            Ok(v) => {
                store.complete(scope, key, done_ttl).await?;
                Ok(Processed::Ran(v))
            }
            Err(e) => {
                // Best effort: if this fails the lease simply expires.
                let _ = store.release(scope, key).await;
                Err(ProcessError::Handler(e))
            }
        },
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn memory_lifecycle() {
        let s = MemoryDedup::new();
        assert_eq!(s.claim("c", "k", Duration::from_millis(50)).await.unwrap(), Claim::Acquired);
        assert_eq!(s.claim("c", "k", Duration::from_millis(50)).await.unwrap(), Claim::InFlight);
        assert_eq!(s.claim("other", "k", Duration::from_millis(50)).await.unwrap(), Claim::Acquired);
        tokio::time::sleep(Duration::from_millis(60)).await;
        assert_eq!(s.claim("c", "k", Duration::from_secs(5)).await.unwrap(), Claim::Acquired, "lease expired");
        s.complete("c", "k", Duration::from_secs(5)).await.unwrap();
        assert_eq!(s.claim("c", "k", Duration::from_secs(5)).await.unwrap(), Claim::Done);
        s.release("c", "k").await.unwrap();
        assert_eq!(s.claim("c", "k", Duration::from_secs(5)).await.unwrap(), Claim::Done, "release never undoes done");
    }

    type R<T> = std::result::Result<Processed<T>, ProcessError<&'static str>>;

    #[tokio::test]
    async fn process_once_runs_once_and_releases_on_failure() {
        let s = MemoryDedup::new();
        let lease = Duration::from_secs(5);
        let ttl = Duration::from_secs(60);
        let r: R<i32> = process_once(&s, "x", "k", lease, ttl, || async { Ok(1) }).await;
        assert_eq!(r.unwrap(), Processed::Ran(1));
        let r: R<i32> = process_once(&s, "x", "k", lease, ttl, || async { panic!("must not run") }).await;
        assert_eq!(r.unwrap(), Processed::Duplicate);
        let r: R<i32> = process_once(&s, "x", "k2", lease, ttl, || async { Err("boom") }).await;
        assert!(matches!(r, Err(ProcessError::Handler("boom"))));
        let r: R<i32> = process_once(&s, "x", "k2", lease, ttl, || async { Ok(2) }).await;
        assert_eq!(r.unwrap(), Processed::Ran(2), "released after failure, retried immediately");
    }
}
