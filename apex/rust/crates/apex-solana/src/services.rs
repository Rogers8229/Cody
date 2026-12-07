//! Background state the hot path reads without a network round trip: the latest
//! blockhash and the priority-fee distribution. Refreshed by tasks; read lock-free
//! enough (a short `RwLock` read) to stay far inside the latency budget.

use crate::rpc::RpcClient;
use parking_lot::RwLock;
use solana_address::Address as Pubkey;
use solana_hash::Hash;
use std::sync::Arc;
use std::time::{Duration, Instant};
use tokio_util::sync::CancellationToken;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Blockhash {
    pub hash: Hash,
    pub last_valid_block_height: u64,
    pub slot: u64,
    pub fetched_at: Instant,
}

/// The newest `confirmed` blockhash. A blockhash stays valid for ~150 blocks (about a
/// minute); `max_age` bounds how stale a cached one may be before callers must refuse.
#[derive(Default)]
pub struct BlockhashCache {
    current: RwLock<Option<Blockhash>>,
}

impl BlockhashCache {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn set(&self, b: Blockhash) {
        let mut cur = self.current.write();
        if cur.is_none_or(|c| b.slot >= c.slot) {
            *cur = Some(b);
        }
    }

    pub fn get(&self, max_age: Duration) -> Option<Blockhash> {
        self.current.read().filter(|b| b.fetched_at.elapsed() <= max_age)
    }

    pub async fn refresh(&self, rpc: &RpcClient) -> Result<Blockhash, crate::rpc::RpcError> {
        let (hash, lvbh, slot) = rpc.get_latest_blockhash("confirmed").await?;
        let b = Blockhash { hash, last_valid_block_height: lvbh, slot, fetched_at: Instant::now() };
        self.set(b);
        Ok(b)
    }

    pub fn spawn(self: &Arc<Self>, rpc: Arc<RpcClient>, every: Duration, cancel: CancellationToken) -> tokio::task::JoinHandle<()> {
        let me = self.clone();
        tokio::spawn(async move {
            let mut tick = tokio::time::interval(every);
            tick.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Delay);
            loop {
                tokio::select! {
                    _ = cancel.cancelled() => return,
                    _ = tick.tick() => {
                        if let Err(e) = me.refresh(&rpc).await {
                            metrics::counter!("apex_solana_blockhash_refresh_errors_total").increment(1);
                            tracing::warn!(error = %e, "blockhash refresh failed");
                        }
                    }
                }
            }
        })
    }
}

/// Recent prioritization fees for the accounts our transactions write-lock.
#[derive(Default)]
pub struct PriorityFeeOracle {
    samples: RwLock<(Vec<u64>, Option<Instant>)>,
}

impl PriorityFeeOracle {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn set_samples(&self, mut fees: Vec<u64>) {
        fees.sort_unstable();
        *self.samples.write() = (fees, Some(Instant::now()));
    }

    /// The `percentile` (0-100) fee in micro-lamports/CU, clamped to `[min, max]`.
    /// With no samples yet, `min`.
    pub fn price(&self, percentile: u8, min: u64, max: u64) -> u64 {
        let s = self.samples.read();
        let fees = &s.0;
        if fees.is_empty() {
            return min.min(max);
        }
        let idx = ((fees.len() - 1) as f64 * f64::from(percentile.min(100)) / 100.0).round() as usize;
        fees[idx].clamp(min, max.max(min))
    }

    pub fn age(&self) -> Option<Duration> {
        self.samples.read().1.map(|t| t.elapsed())
    }

    pub async fn refresh(&self, rpc: &RpcClient, accounts: &[Pubkey]) -> Result<(), crate::rpc::RpcError> {
        let fees = rpc.get_recent_prioritization_fees(accounts).await?;
        self.set_samples(fees.into_iter().map(|(_, f)| f).collect());
        Ok(())
    }

    pub fn spawn(
        self: &Arc<Self>,
        rpc: Arc<RpcClient>,
        accounts: Vec<Pubkey>,
        every: Duration,
        cancel: CancellationToken,
    ) -> tokio::task::JoinHandle<()> {
        let me = self.clone();
        tokio::spawn(async move {
            let mut tick = tokio::time::interval(every);
            tick.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Delay);
            loop {
                tokio::select! {
                    _ = cancel.cancelled() => return,
                    _ = tick.tick() => {
                        if let Err(e) = me.refresh(&rpc, &accounts).await {
                            tracing::warn!(error = %e, "priority fee refresh failed");
                        }
                    }
                }
            }
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn percentiles_and_clamps() {
        let o = PriorityFeeOracle::new();
        assert_eq!(o.price(75, 1_000, 50_000), 1_000, "no samples: floor");
        o.set_samples((1..=100).map(|i| i * 1_000).collect());
        assert_eq!(o.price(50, 0, u64::MAX), 51_000);
        assert_eq!(o.price(100, 0, u64::MAX), 100_000);
        assert_eq!(o.price(0, 0, u64::MAX), 1_000);
        assert_eq!(o.price(99, 0, 20_000), 20_000, "capped");
        assert_eq!(o.price(1, 5_000, 20_000), 5_000, "floored");
    }

    #[test]
    fn blockhash_cache_keeps_newest_and_expires() {
        let c = BlockhashCache::new();
        let b = |slot| Blockhash { hash: Hash::new_from_array([slot as u8; 32]), last_valid_block_height: slot + 150, slot, fetched_at: Instant::now() };
        c.set(b(10));
        c.set(b(9)); // older answer arriving late
        assert_eq!(c.get(Duration::from_secs(5)).unwrap().slot, 10);
        assert!(c.get(Duration::ZERO).is_none() || c.get(Duration::ZERO).unwrap().fetched_at.elapsed() == Duration::ZERO);
    }
}
