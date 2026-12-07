//! Token signals: "something tradeable just appeared or changed state".

use crate::chain::{Chain, Commitment, Venue};
use crate::envelope::Message;
use crate::ids::IdempotencyKey;
use serde::{Deserialize, Serialize};

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum SignalKind {
    /// A new token launched (e.g. Pump.fun `create`).
    Launch,
    /// A bonding curve sold out; migration to an AMM follows.
    CurveComplete,
    /// A bonding-curve token migrated to an AMM pool (implies the pool was created).
    Graduated,
    /// A new AMM pool appeared outside a graduation.
    PoolCreated,
}

impl SignalKind {
    pub const fn as_str(self) -> &'static str {
        match self {
            SignalKind::Launch => "launch",
            SignalKind::CurveComplete => "curve_complete",
            SignalKind::Graduated => "graduated",
            SignalKind::PoolCreated => "pool_created",
        }
    }
}

/// Static token facts known at detection time.
#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
pub struct TokenMeta {
    pub name: Option<String>,
    pub symbol: Option<String>,
    pub uri: Option<String>,
    /// Token program (Solana: SPL Token or Token-2022).
    pub token_program: Option<String>,
    pub decimals: Option<u8>,
    /// Venue-specific flags, e.g. `mayhem`, `cashback`, `token_2022`, `non_sol_quote`.
    #[serde(default)]
    pub flags: Vec<String>,
}

/// Reserves at detection time, in base units (decimal strings on the wire).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct LiquiditySnapshot {
    #[serde(with = "crate::order::amount")]
    pub token_reserve: u128,
    #[serde(with = "crate::order::amount")]
    pub quote_reserve: u128,
    /// Quote currency (Solana: the SOL native mint for SOL-quoted pools).
    pub quote_token: String,
    /// True for bonding-curve virtual reserves (price math), false for real pool balances.
    pub is_virtual: bool,
}

/// `TokenSignal{chain, token, pool, age_ms, source}` from the master spec, plus the
/// context a consumer needs to act without another RPC round trip.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct TokenSignal {
    pub chain: Chain,
    pub kind: SignalKind,
    pub venue: Venue,
    /// Mint (Solana) or contract address (EVM).
    pub token: String,
    /// Bonding curve, pool or pair address.
    pub pool: Option<String>,
    /// Milliseconds between the event's slot/block first being seen and emission.
    pub age_ms: u64,
    /// Which feed produced it, e.g. `solana.ws:<endpoint label>`.
    pub source: String,
    /// Transaction signature / hash carrying the event.
    pub tx: String,
    /// Slot (Solana) or block number (EVM).
    pub slot: u64,
    pub commitment: Commitment,
    /// Local receive time of the underlying notification, Unix ns.
    pub observed_at_ns: u64,
    /// On-chain event timestamp (Unix seconds) when the event carries one.
    pub block_time_s: Option<i64>,
    pub creator: Option<String>,
    pub meta: Option<TokenMeta>,
    pub liquidity: Option<LiquiditySnapshot>,
}

impl Message for TokenSignal {
    const KIND: &'static str = "token_signal";
}

impl TokenSignal {
    /// Semantic idempotency key: one launch per mint, one graduation per mint, one
    /// creation per pool, however many times or by however many feeds it is seen.
    pub fn idempotency_key(&self) -> IdempotencyKey {
        let subject = match self.kind {
            SignalKind::Launch | SignalKind::CurveComplete | SignalKind::Graduated => self.token.as_str(),
            SignalKind::PoolCreated => self.pool.as_deref().unwrap_or(self.token.as_str()),
        };
        IdempotencyKey::from_parts(&[self.chain.as_str(), self.venue.as_str(), self.kind.as_str(), subject])
    }

    /// Bus subject for this signal.
    pub fn subject(&self) -> String {
        format!("apex.signal.token.{}", self.chain.as_str())
    }
}

/// One trade on a venue, for momentum / order-flow agents (`apex.tick.<chain>.<venue>`).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct TradeTick {
    pub chain: Chain,
    pub venue: Venue,
    pub token: String,
    pub side: crate::order::Side,
    #[serde(with = "crate::order::amount")]
    pub quote_amount: u128,
    #[serde(with = "crate::order::amount")]
    pub token_amount: u128,
    pub trader: String,
    /// Post-trade reserves (virtual for bonding curves).
    #[serde(with = "crate::order::amount")]
    pub quote_reserve: u128,
    #[serde(with = "crate::order::amount")]
    pub token_reserve: u128,
    pub slot: u64,
    pub tx: String,
    pub observed_at_ns: u64,
    #[serde(default)]
    pub flags: Vec<String>,
}

impl Message for TradeTick {
    const KIND: &'static str = "trade_tick";
}

/// Liveness and health of an agent (`apex.heartbeat.<agent>`), for the
/// orchestrator's SLA monitors and dashboards.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Heartbeat {
    pub agent: String,
    pub instance: String,
    pub started_at_ns: u64,
    pub uptime_secs: u64,
    /// Agent-specific counters.
    #[serde(default)]
    pub stats: serde_json::Value,
}

impl Message for Heartbeat {
    const KIND: &'static str = "heartbeat";
}

#[cfg(test)]
mod tests {
    use super::*;

    fn sample(kind: SignalKind) -> TokenSignal {
        TokenSignal {
            chain: Chain::Solana,
            kind,
            venue: Venue::PumpFun,
            token: "Mint".into(),
            pool: Some("Pool".into()),
            age_ms: 3,
            source: "solana.ws:a".into(),
            tx: "sig".into(),
            slot: 1,
            commitment: Commitment::Processed,
            observed_at_ns: 1,
            block_time_s: None,
            creator: None,
            meta: None,
            liquidity: Some(LiquiditySnapshot {
                token_reserve: 1_073_000_000_000_000,
                quote_reserve: 30_000_000_000,
                quote_token: "So11111111111111111111111111111111111111112".into(),
                is_virtual: true,
            }),
        }
    }

    #[test]
    fn keys_are_semantic() {
        let a = sample(SignalKind::Launch);
        let mut b = a.clone();
        b.tx = "another-copy".into();
        b.source = "solana.ws:b".into();
        assert_eq!(a.idempotency_key(), b.idempotency_key());
        assert_eq!(a.idempotency_key().as_str(), "solana:pumpfun:launch:Mint");
        assert_eq!(sample(SignalKind::PoolCreated).idempotency_key().as_str(), "solana:pumpfun:pool_created:Pool");
    }

    #[test]
    fn amounts_travel_as_strings() {
        let s = sample(SignalKind::Launch);
        let json = serde_json::to_value(&s).unwrap();
        assert_eq!(json["liquidity"]["token_reserve"], "1073000000000000");
        assert_eq!(json["kind"], "launch");
        assert_eq!(json["venue"], "pumpfun");
        let back: TokenSignal = serde_json::from_value(json).unwrap();
        assert_eq!(back, s);
    }
}
