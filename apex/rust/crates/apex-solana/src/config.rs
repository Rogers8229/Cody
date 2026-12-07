//! `[solana]` configuration. RPC/WS URLs usually embed API keys: keep them in the
//! environment and reference them as `${VAR}` in the TOML.

use crate::feed::FeedConfig;
use crate::jito::JitoConfig;
use crate::jupiter::JupiterConfig;
use serde::{Deserialize, Serialize};

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Endpoint {
    pub label: String,
    pub url: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct FeeSettings {
    /// Percentile of recent priority fees used when the order does not say.
    #[serde(default = "p75")]
    pub percentile: u8,
    #[serde(default = "min_fee")]
    pub min_micro_lamports: u64,
    #[serde(default = "max_fee")]
    pub max_micro_lamports: u64,
    #[serde(default = "fee_refresh")]
    pub refresh_ms: u64,
}

fn p75() -> u8 {
    75
}
fn min_fee() -> u64 {
    10_000
}
fn max_fee() -> u64 {
    5_000_000
}
fn fee_refresh() -> u64 {
    2_000
}

impl Default for FeeSettings {
    fn default() -> Self {
        Self { percentile: p75(), min_micro_lamports: min_fee(), max_micro_lamports: max_fee(), refresh_ms: fee_refresh() }
    }
}

/// Compute-unit limits per transaction shape. Priority fees are paid on the limit,
/// not on usage, so these are measured values plus a margin (see the live checks).
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ComputeUnits {
    #[serde(default = "cu_buy")]
    pub pump_buy: u32,
    #[serde(default = "cu_sell")]
    pub pump_sell: u32,
    #[serde(default = "cu_jup")]
    pub jupiter: u32,
    #[serde(default = "cu_rt")]
    pub round_trip: u32,
}

fn cu_buy() -> u32 {
    150_000
}
fn cu_sell() -> u32 {
    120_000
}
fn cu_jup() -> u32 {
    600_000
}
fn cu_rt() -> u32 {
    1_000_000
}

impl Default for ComputeUnits {
    fn default() -> Self {
        Self { pump_buy: cu_buy(), pump_sell: cu_sell(), jupiter: cu_jup(), round_trip: cu_rt() }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SolanaConfig {
    pub rpc: Vec<Endpoint>,
    #[serde(default)]
    pub ws: Vec<Endpoint>,
    #[serde(default = "processed")]
    pub feed_commitment: String,
    #[serde(default = "hedge")]
    pub hedge_after_ms: u64,
    #[serde(default = "rpc_timeout")]
    pub rpc_timeout_ms: u64,
    #[serde(default)]
    pub feed: FeedConfig,
    #[serde(default)]
    pub jupiter: JupiterConfig,
    #[serde(default)]
    pub jito: Option<JitoConfig>,
    #[serde(default)]
    pub fees: FeeSettings,
    #[serde(default)]
    pub compute_units: ComputeUnits,
    #[serde(default = "bh_refresh")]
    pub blockhash_refresh_ms: u64,
    #[serde(default = "bh_age")]
    pub blockhash_max_age_ms: u64,
    /// Keypair file (solana-keygen JSON). `APEX_SOLANA_KEYPAIR_B58` in the
    /// environment takes precedence. Without either, an ephemeral wallet is used and
    /// only `dry_run` is allowed.
    #[serde(default)]
    pub keypair_path: Option<String>,
    /// A funded system account used as fee payer for *simulations only* when the
    /// trading wallet cannot cover the simulated amount (paper trading).
    #[serde(default)]
    pub simulation_payer: Option<String>,
    /// Paper mode: identical code paths, but the broadcast layer simulates instead of
    /// sending (master spec: `DRY_RUN` flips only the broadcast layer).
    #[serde(default)]
    pub dry_run: bool,
}

fn processed() -> String {
    "processed".into()
}
fn hedge() -> u64 {
    250
}
fn rpc_timeout() -> u64 {
    8_000
}
fn bh_refresh() -> u64 {
    1_000
}
fn bh_age() -> u64 {
    30_000
}

impl SolanaConfig {
    /// Public mainnet endpoints: fine for development and feed validation, rate
    /// limited for production.
    pub fn public_mainnet() -> Self {
        Self {
            rpc: vec![Endpoint { label: "public".into(), url: "https://api.mainnet-beta.solana.com".into() }],
            ws: vec![Endpoint { label: "public".into(), url: "wss://api.mainnet-beta.solana.com".into() }],
            feed_commitment: processed(),
            hedge_after_ms: hedge(),
            rpc_timeout_ms: rpc_timeout(),
            feed: FeedConfig::default(),
            jupiter: JupiterConfig::default(),
            jito: None,
            fees: FeeSettings::default(),
            compute_units: ComputeUnits::default(),
            blockhash_refresh_ms: bh_refresh(),
            blockhash_max_age_ms: bh_age(),
            keypair_path: None,
            simulation_payer: None,
            dry_run: true,
        }
    }
}
