//! The chain-adapter contract the executor drives.
//!
//! Every chain implements the same lifecycle: quote → prepare (build + sign) →
//! simulate → broadcast → status. Adapters do not size, score or decide; they make
//! a decided order happen on one chain and report what actually happened.
//!
//! Prime directive 2 ("only physically impossible trades are skipped") maps onto
//! three error variants: [`AdapterError::NoLiquidity`], [`AdapterError::Simulation`]
//! (including a failed sell simulation) and [`AdapterError::ChainHalted`].

use crate::chain::Chain;
use crate::order::{
    BroadcastReceipt, Holdings, OrderIntent, OrderStatus, PreparedOrder, Quote, QuoteRequest, RoundTripSim,
    SimOutcome,
};
use async_trait::async_trait;

#[derive(Debug, thiserror::Error)]
pub enum AdapterError {
    #[error("no liquidity: {0}")]
    NoLiquidity(String),
    #[error("simulation failed: {0}")]
    Simulation(String),
    #[error("chain halted: {0}")]
    ChainHalted(String),
    #[error("unsupported: {0}")]
    Unsupported(String),
    #[error("invalid order: {0}")]
    Invalid(String),
    #[error("rpc error: {0}")]
    Rpc(String),
    #[error("timed out: {0}")]
    Timeout(String),
    #[error("{0}")]
    Other(String),
}

impl AdapterError {
    /// True when the trade is physically impossible right now (spec: the only
    /// allowed reasons to skip a trade).
    pub fn is_physical_skip(&self) -> bool {
        matches!(self, AdapterError::NoLiquidity(_) | AdapterError::Simulation(_) | AdapterError::ChainHalted(_))
    }

    /// True when retrying the same call may succeed (transport-level failures).
    pub fn is_retryable(&self) -> bool {
        matches!(self, AdapterError::Rpc(_) | AdapterError::Timeout(_))
    }
}

#[async_trait]
pub trait ChainAdapter: Send + Sync {
    fn chain(&self) -> Chain;

    /// Price an order without building it.
    async fn quote(&self, req: &QuoteRequest) -> Result<Quote, AdapterError>;

    /// Build and sign the transaction(s) for an order. Calling `prepare` twice for
    /// the same `order_id` yields independent transactions: callers must not
    /// broadcast both unless they are mutually exclusive (same durable nonce).
    async fn prepare(&self, intent: &OrderIntent) -> Result<PreparedOrder, AdapterError>;

    /// Simulate a prepared order against current chain state.
    async fn simulate(&self, order: &PreparedOrder) -> Result<SimOutcome, AdapterError>;

    /// Buy `quote_amount` of `token` and sell it all back in one simulated
    /// transaction. A failed sell leg is reported in the result, not as an error.
    async fn simulate_round_trip(&self, token: &str, quote_amount: u128) -> Result<RoundTripSim, AdapterError>;

    /// Submit on every configured path at once.
    async fn broadcast(&self, order: &PreparedOrder) -> Result<BroadcastReceipt, AdapterError>;

    /// Where a broadcast order stands. `Expired` is only returned once the order can
    /// provably no longer land.
    async fn status(&self, receipt: &BroadcastReceipt) -> Result<OrderStatus, AdapterError>;

    /// Native and token balances, for restart reconciliation against the ledger.
    async fn holdings(&self, owner: &str) -> Result<Holdings, AdapterError>;
}
