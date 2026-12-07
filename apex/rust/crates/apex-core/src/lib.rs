//! Shared domain types for APEX DESK.
//!
//! Everything that crosses a process boundary (the event bus, the Rust/Python split)
//! is defined here once, with serde attributes chosen so the MessagePack and JSON
//! encodings are identical in Rust and in the Python warm path:
//! snake_case field names, enums as lowercase strings, integers for amounts.

pub mod adapter;
pub mod chain;
pub mod config;
pub mod envelope;
pub mod ids;
pub mod order;
pub mod profile;
pub mod signal;
pub mod time;
pub mod trace;

pub use adapter::{AdapterError, ChainAdapter};
pub use chain::{Chain, Commitment, Venue};
pub use envelope::{Envelope, Hop, Message, SCHEMA_VERSION};
pub use ids::{IdempotencyKey, OrderId};
pub use order::{
    BroadcastReceipt, ExecPolicy, Expiry, Holding, Holdings, OrderIntent, OrderStatus, PathResult, PreparedOrder, Quote,
    QuoteRequest, QuoteRoute, RoundTripSim, Side, SimOutcome,
};
pub use signal::{Heartbeat, LiquiditySnapshot, SignalKind, TokenMeta, TokenSignal, TradeTick};
pub use profile::Profile;
pub use trace::TraceContext;
