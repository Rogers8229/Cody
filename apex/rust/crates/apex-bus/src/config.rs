//! Bus configuration (`[bus]` in `configs/apex.toml`) and connection.
//!
//! Every agent, Rust or Python, must use the same backend: a message published to
//! Redis is invisible to a consumer on NATS. `fallback_to_redis` therefore applies at
//! startup only, and should be enabled on every agent or on none.

use crate::bus::Bus;
use crate::codec::Codec;
use crate::error::{BusError, Result};
use crate::memory::MemoryTransport;
use crate::nats::NatsTransport;
use crate::redis_streams::RedisTransport;
use crate::topology::Topology;
use crate::transport::Transport;
use serde::{Deserialize, Serialize};
use std::sync::Arc;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Backend {
    #[default]
    Nats,
    Redis,
    Memory,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct BusConfig {
    #[serde(default)]
    pub backend: Backend,
    #[serde(default = "default_nats_url")]
    pub nats_url: String,
    #[serde(default)]
    pub redis_url: Option<String>,
    /// If NATS is unreachable at startup, use Redis Streams instead.
    #[serde(default)]
    pub fallback_to_redis: bool,
    #[serde(default)]
    pub codec: Codec,
    /// Topology file; defaults to the copy embedded at build time.
    #[serde(default)]
    pub topology_file: Option<String>,
    /// Key prefix (hash tag) for the Redis backend.
    #[serde(default = "default_prefix")]
    pub redis_prefix: String,
    /// Prefix for every subject and stream, to run isolated desks on one broker.
    #[serde(default)]
    pub namespace: Option<String>,
    #[serde(default = "default_client")]
    pub client_name: String,
}

fn default_nats_url() -> String {
    "nats://127.0.0.1:4222".into()
}
fn default_prefix() -> String {
    "apex".into()
}
fn default_client() -> String {
    "apex".into()
}

impl Default for BusConfig {
    fn default() -> Self {
        Self {
            backend: Backend::Nats,
            nats_url: default_nats_url(),
            redis_url: None,
            fallback_to_redis: false,
            codec: Codec::Msgpack,
            topology_file: None,
            redis_prefix: default_prefix(),
            namespace: None,
            client_name: default_client(),
        }
    }
}

impl BusConfig {
    pub fn memory() -> Self {
        Self { backend: Backend::Memory, ..Self::default() }
    }

    pub fn topology(&self) -> Result<Topology> {
        let base = match &self.topology_file {
            Some(path) => Topology::load(path)?,
            None => Topology::default_apex(),
        };
        Ok(match &self.namespace {
            Some(ns) => base.namespaced(ns),
            None => base,
        })
    }
}

/// Connect, apply the topology, and return a ready bus.
pub async fn connect(cfg: &BusConfig) -> Result<Bus> {
    let topology = cfg.topology()?;
    let redis = || async {
        let url = cfg.redis_url.as_deref().ok_or_else(|| BusError::Config("redis_url is not set".into()))?;
        Ok::<_, BusError>(Arc::new(RedisTransport::connect(url, &cfg.redis_prefix).await?) as Arc<dyn Transport>)
    };
    let transport: Arc<dyn Transport> = match cfg.backend {
        Backend::Memory => Arc::new(MemoryTransport::new()),
        Backend::Redis => redis().await?,
        Backend::Nats => match NatsTransport::connect(&cfg.nats_url, &cfg.client_name).await {
            Ok(t) => Arc::new(t),
            Err(e) if cfg.fallback_to_redis && cfg.redis_url.is_some() => {
                tracing::error!(error = %e, "NATS unreachable at startup: falling back to Redis Streams");
                metrics::counter!("apex_bus_backend_fallback_total").increment(1);
                redis().await?
            }
            Err(e) => return Err(e),
        },
    };
    let mut bus = Bus::new(transport, topology).with_codec(cfg.codec);
    if let Some(ns) = &cfg.namespace {
        bus = bus.with_namespace(ns.clone());
    }
    bus.ensure_topology().await?;
    tracing::info!(backend = bus.backend(), "event bus ready");
    Ok(bus)
}
