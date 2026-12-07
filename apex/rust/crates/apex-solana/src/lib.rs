//! APEX DESK Solana chain adapter.
//!
//! * **Ingestion** ([`feed`], [`ws`]): `logsSubscribe` on Pump.fun, PumpSwap and
//!   Raydium over several WebSocket endpoints; stack-attributed log decoding (no
//!   spoofed events); dedup; `TokenSignal`s with semantic idempotency keys.
//! * **Pricing and execution** ([`pumpfun`], [`jupiter`], [`tx`], [`jito`]): local
//!   lamport-exact Pump.fun quotes from cached curve state; Jupiter for everything
//!   else; v0 transactions with priority fees, optional Jito tips and durable nonces;
//!   fan-out broadcast to every RPC and block engine.
//! * **Simulation** ([`adapter`]): buy-then-sell in one simulated transaction (the
//!   sell-side honeypot check), and per-order simulation.
//! * **Reconciliation**: native and token holdings for restart recovery.
//!
//! Layouts were validated against mainnet on 2026-12-06; see
//! `apex/docs/findings/2026-12-06-mainnet-validation.md`.

pub mod adapter;
pub mod borsh;
pub mod config;
pub mod consts;
pub mod feed;
pub mod jito;
pub mod jupiter;
pub mod launches;
pub mod logs;
pub mod pumpfun;
pub mod rpc;
pub mod services;
pub mod spl;
pub mod tx;
pub mod util;
pub mod ws;

pub use adapter::{load_wallet, PrepareOptions, SolanaAdapter};

/// Install rustls's process-wide crypto provider (aws-lc-rs) unless one is set.
///
/// A binary that links both `ring` (async-nats) and `aws-lc-rs` (reqwest) gets no
/// automatic default, and the first TLS handshake panics. Called by the adapter and
/// the WebSocket client; idempotent and cheap.
pub fn ensure_crypto_provider() {
    if rustls::crypto::CryptoProvider::get_default().is_none() {
        let _ = rustls::crypto::aws_lc_rs::default_provider().install_default();
    }
}
pub use config::SolanaConfig;
pub use feed::{CurveCache, FeedConfig, FeedEvent, LaunchFeed};
pub use solana_address::Address as Pubkey;
