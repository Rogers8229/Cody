//! `apex-hotpath`: the Rust hot-path daemon.
//!
//! `run` connects the event bus, starts the Solana adapter (blockhash, priority fees,
//! Pump.fun state) and its launch feed, and publishes every `TokenSignal` to
//! `apex.signal.token.solana` with a semantic idempotency key, plus heartbeats and
//! Prometheus metrics. Later modules (rug oracle, executor, sentinel, strategist)
//! attach to the same process and bus.
//!
//! Operational commands:
//! * `feed`: print live signals as JSON lines, no bus (feed check).
//! * `roundtrip --mint <MINT>`: simulate a buy-then-sell (read-only honeypot check).
//! * `bus-check`: publish and consume heartbeats, print bus latency.

use anyhow::{bail, Context, Result};
use apex_bus::{BusConfig, ConsumerSpec, DeliverPolicy};
use apex_core::adapter::ChainAdapter;
use apex_core::envelope::Envelope;
use apex_core::ids::IdempotencyKey;
use apex_core::profile::Profile;
use apex_core::signal::{Heartbeat, TokenSignal, TradeTick};
use apex_core::time::{nanos_since, unix_nanos};
use apex_solana::{load_wallet, FeedEvent, Pubkey, SolanaAdapter, SolanaConfig};
use clap::{Parser, Subcommand};
use serde::Deserialize;
use std::path::{Path, PathBuf};
use std::str::FromStr;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Arc;
use std::time::{Duration, Instant};
use tokio::sync::{mpsc, Semaphore};
use tokio_util::sync::CancellationToken;

#[derive(Parser)]
#[command(name = "apex-hotpath", version, about = "APEX DESK hot path")]
struct Cli {
    /// Desk configuration (TOML, `${ENV}` expanded).
    #[arg(long, env = "APEX_CONFIG", default_value = "configs/apex.toml")]
    config: PathBuf,
    #[command(subcommand)]
    cmd: Cmd,
}

#[derive(Subcommand)]
enum Cmd {
    /// Run the hot path: Solana launch feed onto the event bus.
    Run,
    /// Print live signals as JSON lines for a while (no bus).
    Feed {
        #[arg(long, default_value_t = 60)]
        secs: u64,
    },
    /// Simulate a buy-then-sell round trip on a Pump.fun curve (read-only).
    Roundtrip {
        #[arg(long)]
        mint: String,
        #[arg(long, default_value_t = 0.01)]
        sol: f64,
        /// Funded system account to simulate as (defaults to config / wallet).
        #[arg(long)]
        payer: Option<String>,
    },
    /// Publish and consume heartbeats through the configured bus; print latency.
    BusCheck {
        #[arg(long, default_value_t = 1000)]
        n: u32,
    },
}

#[derive(Debug, Deserialize)]
struct DeskSection {
    name: String,
    profile: String,
}

#[derive(Debug, Deserialize)]
struct MetricsSection {
    listen: String,
}

#[derive(Debug, Deserialize)]
struct HotpathSection {
    #[serde(default)]
    publish_ticks: bool,
    #[serde(default = "five")]
    heartbeat_secs: u64,
    #[serde(default = "thirty")]
    stats_log_secs: u64,
}

fn five() -> u64 {
    5
}
fn thirty() -> u64 {
    30
}

#[derive(Debug, Deserialize)]
struct AppConfig {
    desk: DeskSection,
    metrics: MetricsSection,
    bus: BusConfig,
    hotpath: HotpathSection,
    solana: SolanaConfig,
}

fn env_flag(name: &str) -> Option<bool> {
    std::env::var(name).ok().map(|v| matches!(v.trim().to_ascii_lowercase().as_str(), "1" | "true" | "yes" | "on"))
}

fn load_config(path: &Path) -> Result<AppConfig> {
    let mut cfg: AppConfig = apex_core::config::load_toml(path).with_context(|| format!("loading {}", path.display()))?;
    // drop optional endpoints whose URL expanded to nothing
    cfg.solana.rpc.retain(|e| !e.url.trim().is_empty());
    cfg.solana.ws.retain(|e| !e.url.trim().is_empty());
    if cfg.solana.keypair_path.as_deref().is_some_and(|p| p.trim().is_empty()) {
        cfg.solana.keypair_path = None;
    }
    if cfg.solana.simulation_payer.as_deref().is_some_and(|p| p.trim().is_empty()) {
        cfg.solana.simulation_payer = None;
    }
    if let Some(dry) = env_flag("APEX_DRY_RUN").or_else(|| env_flag("DRY_RUN")) {
        cfg.solana.dry_run = dry;
    }
    if cfg.solana.rpc.is_empty() {
        bail!("no Solana RPC endpoint configured");
    }
    Ok(cfg)
}

fn load_profile(cfg_path: &Path, name: &str) -> Result<Profile> {
    let dir = cfg_path.parent().unwrap_or_else(|| Path::new("."));
    let path = dir.join("profiles").join(format!("{name}.toml"));
    let text = std::fs::read_to_string(&path).with_context(|| format!("reading profile {}", path.display()))?;
    Ok(Profile::parse(&text)?)
}

fn init_tracing() {
    use tracing_subscriber::EnvFilter;
    let filter = EnvFilter::try_from_default_env().unwrap_or_else(|_| EnvFilter::new("info"));
    if env_flag("APEX_LOG_JSON").unwrap_or(false) {
        tracing_subscriber::fmt().json().with_env_filter(filter).init();
    } else {
        tracing_subscriber::fmt().with_env_filter(filter).init();
    }
}

fn install_metrics(listen: &str) -> Result<()> {
    use metrics_exporter_prometheus::{Matcher, PrometheusBuilder};
    let addr: std::net::SocketAddr = listen.parse().with_context(|| format!("metrics.listen {listen:?}"))?;
    let buckets = [0.0001, 0.00025, 0.0005, 0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5];
    PrometheusBuilder::new()
        .with_http_listener(addr)
        .set_buckets_for_metric(Matcher::Suffix("_seconds".into()), &buckets)?
        .install()
        .context("installing the Prometheus exporter")?;
    tracing::info!(%addr, "metrics on /metrics");
    Ok(())
}

async fn shutdown_signal() {
    let ctrl_c = tokio::signal::ctrl_c();
    #[cfg(unix)]
    {
        let mut term = tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate()).expect("SIGTERM handler");
        tokio::select! { _ = ctrl_c => {}, _ = term.recv() => {} }
    }
    #[cfg(not(unix))]
    ctrl_c.await.ok();
}

#[derive(Default)]
struct Counters {
    signals: AtomicU64,
    duplicates: AtomicU64,
    publish_errors: AtomicU64,
    ticks: AtomicU64,
}

async fn run(cli: &Cli, cfg: AppConfig) -> Result<()> {
    let profile = load_profile(&cli.config, &cfg.desk.profile)?;
    tracing::info!(desk = %cfg.desk.name, profile = %profile.name, dry_run = cfg.solana.dry_run, "starting hot path");
    install_metrics(&cfg.metrics.listen)?;
    let bus = apex_bus::connect(&cfg.bus).await.context("connecting the event bus")?;
    let wallet = load_wallet(&cfg.solana)?;
    if wallet.is_none() {
        tracing::warn!("no wallet configured: paper mode only");
    }
    let adapter = Arc::new(SolanaAdapter::new(cfg.solana.clone(), wallet)?);
    let cancel = CancellationToken::new();
    let mut handles = adapter.start(cancel.clone()).await?;
    let (tx, mut rx) = mpsc::channel(16_384);
    handles.extend(adapter.spawn_launch_feed(tx, cancel.clone()));

    let counters = Arc::new(Counters::default());
    let started_ns = unix_nanos();
    let instance = format!("{}-{}", cfg.desk.name, std::process::id());
    {
        // heartbeats
        let (bus, counters, cancel, instance) = (bus.clone(), counters.clone(), cancel.clone(), instance.clone());
        let curves = adapter.curves().clone();
        let every = Duration::from_secs(cfg.hotpath.heartbeat_secs.max(1));
        handles.push(tokio::spawn(async move {
            let mut t = tokio::time::interval(every);
            loop {
                tokio::select! { _ = cancel.cancelled() => return, _ = t.tick() => {} }
                let hb = Heartbeat {
                    agent: "hotpath".into(),
                    instance: instance.clone(),
                    started_at_ns: started_ns,
                    uptime_secs: nanos_since(started_ns) / 1_000_000_000,
                    stats: serde_json::json!({
                        "signals": counters.signals.load(Ordering::Relaxed),
                        "duplicates": counters.duplicates.load(Ordering::Relaxed),
                        "publish_errors": counters.publish_errors.load(Ordering::Relaxed),
                        "ticks": counters.ticks.load(Ordering::Relaxed),
                        "cached_curves": curves.len(),
                    }),
                };
                let key = IdempotencyKey::from_parts(&["hb", &instance, &unix_nanos().to_string()]);
                if let Err(e) = bus.publish(&bus.subject("apex.heartbeat.hotpath"), &Envelope::new("hotpath", key, hb)).await {
                    tracing::warn!(error = %e, "heartbeat publish failed");
                }
            }
        }));
    }

    let tick_slots = Arc::new(Semaphore::new(256));
    let mut stats = tokio::time::interval(Duration::from_secs(cfg.hotpath.stats_log_secs.max(1)));
    stats.tick().await;
    let shutdown = shutdown_signal();
    tokio::pin!(shutdown);
    let mut failed = false;
    loop {
        tokio::select! {
            _ = &mut shutdown => {
                tracing::info!("shutdown requested");
                break;
            }
            _ = stats.tick() => {
                tracing::info!(
                    signals = counters.signals.load(Ordering::Relaxed),
                    duplicates = counters.duplicates.load(Ordering::Relaxed),
                    publish_errors = counters.publish_errors.load(Ordering::Relaxed),
                    ticks = counters.ticks.load(Ordering::Relaxed),
                    cached_curves = adapter.curves().len(),
                    "hot path stats"
                );
            }
            ev = rx.recv() => match ev {
                None => {
                    tracing::error!("launch feed stopped unexpectedly");
                    failed = true;
                    break;
                }
                Some(FeedEvent::Signal(s)) => publish_signal(&bus, s, &counters).await,
                Some(FeedEvent::Trade(t)) if cfg.hotpath.publish_ticks => {
                    let permit = tick_slots.clone().acquire_owned().await?;
                    let (bus, counters) = (bus.clone(), counters.clone());
                    tokio::spawn(async move {
                        publish_tick(&bus, t, &counters).await;
                        drop(permit);
                    });
                }
                Some(FeedEvent::Trade(_)) => {}
            }
        }
    }
    cancel.cancel();
    for h in handles {
        let _ = tokio::time::timeout(Duration::from_secs(5), h).await;
    }
    if failed {
        bail!("hot path stopped because the launch feed died");
    }
    tracing::info!("stopped");
    Ok(())
}

async fn publish_signal(bus: &apex_bus::Bus, s: TokenSignal, counters: &Counters) {
    let subject = bus.subject(&s.subject());
    let (kind, venue, observed) = (s.kind.as_str(), s.venue.as_str(), s.observed_at_ns);
    let env = Envelope::new("scout.solana", s.idempotency_key(), s);
    match bus.publish(&subject, &env).await {
        Ok(ack) => {
            if ack.duplicate {
                counters.duplicates.fetch_add(1, Ordering::Relaxed);
            } else {
                counters.signals.fetch_add(1, Ordering::Relaxed);
            }
            metrics::counter!("apex_hotpath_signals_total", "kind" => kind, "venue" => venue, "duplicate" => if ack.duplicate { "true" } else { "false" })
                .increment(1);
            // notification received -> durably on the bus
            metrics::histogram!("apex_hotpath_ingest_to_bus_seconds", "kind" => kind).record(nanos_since(observed) as f64 / 1e9);
            tracing::debug!(kind, venue, key = %env.key, "signal published");
        }
        Err(e) => {
            counters.publish_errors.fetch_add(1, Ordering::Relaxed);
            tracing::error!(error = %e, kind, "signal publish failed");
        }
    }
}

async fn publish_tick(bus: &apex_bus::Bus, t: TradeTick, counters: &Counters) {
    let subject = bus.subject(&format!("apex.tick.{}.{}", t.chain.as_str(), t.venue.as_str()));
    let key = IdempotencyKey::from_parts(&["tick", &t.tx, &t.token]);
    if bus.publish(&subject, &Envelope::new("scout.solana", key, t)).await.is_ok() {
        counters.ticks.fetch_add(1, Ordering::Relaxed);
    }
}

async fn feed(cfg: AppConfig, secs: u64) -> Result<()> {
    let adapter = Arc::new(SolanaAdapter::new(SolanaConfig { dry_run: true, ..cfg.solana }, None)?);
    let cancel = CancellationToken::new();
    let (tx, mut rx) = mpsc::channel(16_384);
    let handles = adapter.spawn_launch_feed(tx, cancel.clone());
    let deadline = Instant::now() + Duration::from_secs(secs);
    let mut ages = Vec::new();
    let mut by_kind = std::collections::BTreeMap::<String, u64>::new();
    while let Ok(Some(ev)) = tokio::time::timeout_at(deadline.into(), rx.recv()).await {
        if let FeedEvent::Signal(s) = ev {
            ages.push(s.age_ms);
            *by_kind.entry(format!("{}:{}", s.venue.as_str(), s.kind.as_str())).or_default() += 1;
            println!("{}", serde_json::to_string(&s)?);
        }
    }
    cancel.cancel();
    for h in handles {
        let _ = tokio::time::timeout(Duration::from_secs(3), h).await;
    }
    ages.sort_unstable();
    let p = |q: f64| ages.get(((ages.len().max(1) - 1) as f64 * q).round() as usize).copied().unwrap_or(0);
    eprintln!("{}", serde_json::json!({"seconds": secs, "signals": ages.len(), "by_kind": by_kind, "age_ms": {"p50": p(0.5), "p99": p(0.99), "max": p(1.0)}}));
    Ok(())
}

async fn roundtrip(cfg: AppConfig, mint: &str, sol: f64, payer: Option<String>) -> Result<()> {
    let wallet = load_wallet(&cfg.solana)?;
    let adapter = Arc::new(SolanaAdapter::new(SolanaConfig { dry_run: true, ..cfg.solana }, wallet)?);
    if let Some(p) = payer {
        adapter.set_simulation_payer(Some(Pubkey::from_str(&p).context("--payer")?));
    }
    let cancel = CancellationToken::new();
    let handles = adapter.start(cancel.clone()).await?;
    let lamports = (sol * 1e9).round() as u128;
    let result = adapter.simulate_round_trip(mint, lamports).await;
    cancel.cancel();
    for h in handles {
        let _ = tokio::time::timeout(Duration::from_secs(3), h).await;
    }
    match result {
        Ok(rt) => println!("{}", serde_json::to_string_pretty(&rt)?),
        Err(e) => {
            println!("{}", serde_json::json!({"error": e.to_string(), "physical_skip": e.is_physical_skip()}));
            std::process::exit(2);
        }
    }
    Ok(())
}

async fn bus_check(cfg: AppConfig, n: u32) -> Result<()> {
    let bus = apex_bus::connect(&cfg.bus).await?;
    let subject = bus.subject("apex.heartbeat.buscheck");
    let spec = ConsumerSpec::ephemeral(bus.stream("APEX_HEARTBEAT")).filter(subject.clone()).deliver(DeliverPolicy::New);
    let mut sub = bus.subscribe::<Heartbeat>(spec).await?;
    let publisher = bus.clone();
    let instance = format!("buscheck-{}", std::process::id());
    let pubs = tokio::spawn(async move {
        for i in 0..n {
            let hb = Heartbeat { agent: "buscheck".into(), instance: instance.clone(), started_at_ns: 0, uptime_secs: i as u64, stats: serde_json::Value::Null };
            let key = IdempotencyKey::from_parts(&["buscheck", &instance, &i.to_string()]);
            publisher.publish(&subject, &Envelope::new("buscheck", key, hb)).await?;
        }
        anyhow::Ok(())
    });
    let mut lat = Vec::with_capacity(n as usize);
    while lat.len() < n as usize {
        match tokio::time::timeout(Duration::from_secs(10), sub.next()).await {
            Ok(Some(Ok(r))) => {
                lat.push(r.envelope.age_ns() as f64 / 1e3);
                r.ack().await?;
            }
            Ok(Some(Err(e))) => bail!("subscription error: {e}"),
            _ => bail!("timed out after {} of {n} messages", lat.len()),
        }
    }
    pubs.await??;
    lat.sort_by(f64::total_cmp);
    let p = |q: f64| lat[((lat.len() - 1) as f64 * q).round() as usize];
    println!("{}", serde_json::json!({"backend": bus.backend(), "n": n, "publish_to_receive_us": {"p50": p(0.5), "p99": p(0.99), "max": p(1.0)}}));
    Ok(())
}

#[tokio::main]
async fn main() -> Result<()> {
    let cli = Cli::parse();
    init_tracing();
    apex_solana::ensure_crypto_provider();
    let cfg = load_config(&cli.config)?;
    match &cli.cmd {
        Cmd::Run => run(&cli, cfg).await,
        Cmd::Feed { secs } => feed(cfg, *secs).await,
        Cmd::Roundtrip { mint, sol, payer } => roundtrip(cfg, mint, *sol, payer.clone()).await,
        Cmd::BusCheck { n } => bus_check(cfg, *n).await,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn repository_config_loads_and_selects_a_valid_profile() {
        let path = PathBuf::from(concat!(env!("CARGO_MANIFEST_DIR"), "/../../../configs/apex.toml"));
        let cfg = load_config(&path).unwrap();
        assert_eq!(cfg.solana.rpc.len(), 1, "the empty secondary endpoint is dropped");
        assert!(cfg.solana.keypair_path.is_none() && cfg.solana.simulation_payer.is_none());
        let profile = load_profile(&path, &cfg.desk.profile).unwrap();
        assert_eq!(profile.name, cfg.desk.profile);
        let _ = (ChainAdapter::chain as fn(&SolanaAdapter) -> apex_core::chain::Chain, cfg.desk.name);
    }
}
