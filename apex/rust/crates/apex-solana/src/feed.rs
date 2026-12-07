//! SCOUT's Solana launch feed: merged `logsSubscribe` notifications in,
//! `TokenSignal`s and trade ticks out.
//!
//! Per notification: drop failed transactions (71% of Pump.fun traffic) and
//! repeated signatures (about half of all notifications), then decode only events
//! attributed to the emitting program. Signals carry semantic idempotency keys, so
//! the bus drops copies that other feeds or the fallbacks below produce.
//!
//! Fallbacks, both off the hot path:
//! * Raydium pool creations are resolved by fetching the transaction.
//! * If the runtime truncated a transaction's logs, its Pump.fun events are recovered
//!   from the program's self-CPI event copies (`emit_cpi!`) in the confirmed
//!   transaction's inner instructions.

use crate::consts::{PUMP_AMM_PROGRAM_STR, PUMP_PROGRAM, PUMP_PROGRAM_STR, TOKEN_2022_PROGRAM, WSOL_MINT};
use crate::launches::{raydium_init, resolve_raydium, CreatePoolEvent, RaydiumKind, RaydiumPool, PUMPSWAP_CREATE_POOL};
use crate::logs::{attributed, LogItem};
use crate::pumpfun::curve::CurveState;
use crate::pumpfun::events::{self, CompleteEvent, CompletePumpAmmMigrationEvent, CreateEvent, PumpEvent, TradeEvent};
use crate::rpc::RpcClient;
use crate::util::{unb64, RecentSet, SlotClock};
use crate::ws::LogsNote;
use apex_core::chain::{Chain, Commitment, Venue};
use apex_core::order::Side;
use apex_core::signal::{LiquiditySnapshot, SignalKind, TokenMeta, TokenSignal, TradeTick};
use apex_core::time::unix_nanos;
use parking_lot::RwLock;
use serde::{Deserialize, Serialize};
use solana_address::Address as Pubkey;
use std::collections::{HashMap, HashSet};
use std::sync::Arc;
use std::time::Duration;
use tokio::sync::mpsc;
use tokio_util::sync::CancellationToken;

/// `emit_cpi!` event instruction tag (`sha256("anchor:event")[..8]`, reversed as Anchor stores it).
pub const EVENT_IX_TAG: [u8; 8] = [0xe4, 0x45, 0xa5, 0x2e, 0x51, 0xcb, 0x9a, 0x1d];

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct FeedConfig {
    #[serde(default = "yes")]
    pub pump: bool,
    #[serde(default = "yes")]
    pub pumpswap: bool,
    #[serde(default = "yes")]
    pub raydium: bool,
    /// Emit a `TradeTick` per Pump.fun trade (~650/s on mainnet).
    #[serde(default)]
    pub emit_trades: bool,
    #[serde(default = "dedup_cap")]
    pub dedup_capacity: usize,
    #[serde(default = "curve_cap")]
    pub curve_cache_capacity: usize,
    #[serde(default = "resolve_attempts")]
    pub resolve_attempts: u32,
    #[serde(default = "resolve_interval")]
    pub resolve_interval_ms: u64,
}

fn yes() -> bool {
    true
}
fn dedup_cap() -> usize {
    200_000
}
fn curve_cap() -> usize {
    100_000
}
fn resolve_attempts() -> u32 {
    12
}
fn resolve_interval() -> u64 {
    400
}

impl Default for FeedConfig {
    fn default() -> Self {
        Self {
            pump: true,
            pumpswap: true,
            raydium: true,
            emit_trades: false,
            dedup_capacity: dedup_cap(),
            curve_cache_capacity: curve_cap(),
            resolve_attempts: resolve_attempts(),
            resolve_interval_ms: resolve_interval(),
        }
    }
}

impl FeedConfig {
    pub fn programs(&self) -> Vec<Pubkey> {
        let mut p = Vec::new();
        if self.pump {
            p.push(PUMP_PROGRAM);
        }
        if self.pumpswap {
            p.push(crate::consts::PUMP_AMM_PROGRAM);
        }
        if self.raydium {
            p.push(crate::consts::RAYDIUM_AMM_V4);
            p.push(crate::consts::RAYDIUM_CPMM);
        }
        p
    }
}

/// Latest known state of every recently active Pump.fun curve, so a buy can be
/// priced and built with no RPC round trip.
pub struct CurveCache {
    inner: RwLock<HashMap<Pubkey, CurveState>>,
    cap: usize,
}

impl CurveCache {
    pub fn new(cap: usize) -> Self {
        Self { inner: RwLock::new(HashMap::new()), cap: cap.max(16) }
    }

    pub fn get(&self, mint: &Pubkey) -> Option<CurveState> {
        self.inner.read().get(mint).cloned()
    }

    pub fn upsert(&self, state: CurveState) {
        let mut m = self.inner.write();
        match m.get_mut(&state.mint) {
            Some(cur) if cur.slot > state.slot => {}
            Some(cur) => *cur = state,
            None => {
                if m.len() >= self.cap {
                    // drop the least recently updated tenth
                    let mut slots: Vec<u64> = m.values().map(|c| c.slot).collect();
                    slots.sort_unstable();
                    let cutoff = slots[slots.len() / 10];
                    m.retain(|_, c| c.slot > cutoff);
                }
                m.insert(state.mint, state);
            }
        }
    }

    /// Fold a trade into a cached curve; trades on unknown curves are ignored (the
    /// adapter fetches the account when it needs one).
    pub fn apply_trade(&self, t: &TradeEvent, slot: u64) {
        if let Some(c) = self.inner.write().get_mut(&t.mint) {
            c.apply_trade(t, slot);
        }
    }

    pub fn mark_complete(&self, mint: &Pubkey) {
        if let Some(c) = self.inner.write().get_mut(mint) {
            c.complete = true;
        }
    }

    pub fn len(&self) -> usize {
        self.inner.read().len()
    }

    pub fn is_empty(&self) -> bool {
        self.len() == 0
    }
}

#[derive(Debug, Clone, PartialEq)]
pub enum FeedEvent {
    Signal(TokenSignal),
    Trade(TradeTick),
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum JobKind {
    Raydium(RaydiumKind),
    TruncatedPump,
}

/// Work that needs the confirmed transaction.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Job {
    pub kind: JobKind,
    pub signature: String,
    pub slot: u64,
    pub source: String,
    pub observed_at_ns: u64,
}

#[derive(Debug, Default, Clone, Copy, PartialEq, Eq)]
pub struct FeedStats {
    pub notifications: u64,
    pub failed: u64,
    pub duplicates: u64,
    pub events: u64,
    pub decode_errors: u64,
    pub truncated: u64,
    pub signals: u64,
}

pub struct LaunchFeed {
    cfg: FeedConfig,
    seen: RecentSet<String>,
    clock: SlotClock,
    curves: Arc<CurveCache>,
    pub stats: FeedStats,
}

fn ms(ns: u64) -> u64 {
    ns / 1_000_000
}

fn quote_token(quote_mint: &Pubkey) -> String {
    if *quote_mint == Pubkey::default() { WSOL_MINT.to_string() } else { quote_mint.to_string() }
}

struct Ctx<'a> {
    tx: &'a str,
    slot: u64,
    source: &'a str,
    observed_at_ns: u64,
    age_ms: u64,
    commitment: Commitment,
}

impl<'a> Ctx<'a> {
    fn signal(&self, kind: SignalKind, venue: Venue, token: String, pool: Option<String>) -> TokenSignal {
        TokenSignal {
            chain: Chain::Solana,
            kind,
            venue,
            token,
            pool,
            age_ms: self.age_ms,
            source: self.source.to_owned(),
            tx: self.tx.to_owned(),
            slot: self.slot,
            commitment: self.commitment,
            observed_at_ns: self.observed_at_ns,
            block_time_s: None,
            creator: None,
            meta: None,
            liquidity: None,
        }
    }
}

fn launch_signal(e: &CreateEvent, ctx: &Ctx<'_>) -> TokenSignal {
    let mut flags = Vec::new();
    if e.token_program == TOKEN_2022_PROGRAM {
        flags.push("token_2022".to_owned());
    }
    if e.is_mayhem_mode {
        flags.push("mayhem".to_owned());
    }
    if e.is_cashback_enabled {
        flags.push("cashback".to_owned());
    }
    if e.is_holder_reward {
        flags.push("holder_reward".to_owned());
    }
    if e.quote_mint != Pubkey::default() {
        flags.push("non_sol_quote".to_owned());
    }
    let mut s = ctx.signal(SignalKind::Launch, Venue::PumpFun, e.mint.to_string(), Some(e.bonding_curve.to_string()));
    s.block_time_s = Some(e.timestamp);
    s.creator = Some(e.creator.to_string());
    s.meta = Some(TokenMeta {
        name: Some(e.name.clone()),
        symbol: Some(e.symbol.clone()),
        uri: Some(e.uri.clone()),
        token_program: Some(e.token_program.to_string()),
        decimals: Some(6),
        flags,
    });
    s.liquidity = Some(LiquiditySnapshot {
        token_reserve: e.virtual_token_reserves as u128,
        quote_reserve: if e.virtual_quote_reserves > 0 { e.virtual_quote_reserves } else { e.virtual_sol_reserves } as u128,
        quote_token: quote_token(&e.quote_mint),
        is_virtual: true,
    });
    s
}

fn complete_signal(e: &CompleteEvent, ctx: &Ctx<'_>) -> TokenSignal {
    let mut s = ctx.signal(SignalKind::CurveComplete, Venue::PumpFun, e.mint.to_string(), Some(e.bonding_curve.to_string()));
    s.block_time_s = Some(e.timestamp);
    s
}

fn graduated_signal(e: &CompletePumpAmmMigrationEvent, ctx: &Ctx<'_>) -> TokenSignal {
    let mut s = ctx.signal(SignalKind::Graduated, Venue::PumpSwap, e.mint.to_string(), Some(e.pool.to_string()));
    s.block_time_s = Some(e.timestamp);
    s.liquidity = Some(LiquiditySnapshot {
        token_reserve: e.mint_amount as u128,
        quote_reserve: e.sol_amount as u128,
        quote_token: quote_token(&e.quote_mint),
        is_virtual: false,
    });
    s
}

fn pumpswap_signal(e: &CreatePoolEvent, ctx: &Ctx<'_>) -> TokenSignal {
    // the token is whichever side is not a quote mint (pools exist in both orientations)
    let base_is_token = !crate::consts::is_quote_mint(&e.base_mint) || crate::consts::is_quote_mint(&e.quote_mint);
    let (token, quote, tok_amt, quote_amt, dec) = if base_is_token {
        (e.base_mint, e.quote_mint, e.pool_base_amount, e.pool_quote_amount, e.base_mint_decimals)
    } else {
        (e.quote_mint, e.base_mint, e.pool_quote_amount, e.pool_base_amount, e.quote_mint_decimals)
    };
    let mut s = ctx.signal(SignalKind::PoolCreated, Venue::PumpSwap, token.to_string(), Some(e.pool.to_string()));
    s.block_time_s = Some(e.timestamp);
    s.creator = Some(e.creator.to_string());
    s.meta = Some(TokenMeta {
        decimals: Some(dec),
        flags: if e.is_mayhem_mode { vec!["mayhem".into()] } else { vec![] },
        ..TokenMeta::default()
    });
    s.liquidity = Some(LiquiditySnapshot {
        token_reserve: tok_amt as u128,
        quote_reserve: quote_amt as u128,
        quote_token: quote.to_string(),
        is_virtual: false,
    });
    s
}

pub fn raydium_signal(p: &RaydiumPool, job: &Job, age_ms: u64) -> TokenSignal {
    let a_is_token = !crate::consts::is_quote_mint(&p.mint_a) || crate::consts::is_quote_mint(&p.mint_b);
    let (token, quote, tok_amt, quote_amt) =
        if a_is_token { (p.mint_a, p.mint_b, p.amount_a, p.amount_b) } else { (p.mint_b, p.mint_a, p.amount_b, p.amount_a) };
    let venue = match p.kind {
        RaydiumKind::AmmV4 => Venue::RaydiumAmmV4,
        RaydiumKind::Cpmm => Venue::RaydiumCpmm,
    };
    let ctx = Ctx {
        tx: &job.signature,
        slot: p.slot,
        source: &job.source,
        observed_at_ns: job.observed_at_ns,
        age_ms,
        commitment: Commitment::Confirmed,
    };
    let mut s = ctx.signal(SignalKind::PoolCreated, venue, token.to_string(), Some(p.pool.to_string()));
    s.block_time_s = p.block_time;
    s.creator = Some(p.creator.to_string());
    s.liquidity = Some(LiquiditySnapshot {
        token_reserve: tok_amt as u128,
        quote_reserve: quote_amt as u128,
        quote_token: quote.to_string(),
        is_virtual: false,
    });
    s
}

fn tick(t: &TradeEvent, slot: u64, tx: &str, observed_at_ns: u64) -> TradeTick {
    let mut flags = Vec::new();
    if t.mayhem_mode {
        flags.push("mayhem".to_owned());
    }
    if t.quote_mint != Pubkey::default() {
        flags.push("non_sol_quote".to_owned());
    }
    TradeTick {
        chain: Chain::Solana,
        venue: Venue::PumpFun,
        token: t.mint.to_string(),
        side: if t.is_buy { Side::Buy } else { Side::Sell },
        quote_amount: t.sol_amount as u128,
        token_amount: t.token_amount as u128,
        trader: t.user.to_string(),
        quote_reserve: t.virtual_sol_reserves as u128,
        token_reserve: t.virtual_token_reserves as u128,
        slot,
        tx: tx.to_owned(),
        observed_at_ns,
        flags,
    }
}

impl LaunchFeed {
    pub fn new(cfg: FeedConfig, curves: Arc<CurveCache>) -> Self {
        Self { seen: RecentSet::new(cfg.dedup_capacity), clock: SlotClock::new(), cfg, curves, stats: FeedStats::default() }
    }

    /// Process one notification: events to emit now, and jobs that need the
    /// confirmed transaction.
    pub fn handle(&mut self, note: &LogsNote) -> (Vec<FeedEvent>, Vec<Job>) {
        self.stats.notifications += 1;
        self.clock.observe(note.slot, ms(note.received_ns));
        if note.failed {
            self.stats.failed += 1;
            return (vec![], vec![]);
        }
        if !self.seen.insert(note.signature.clone()) {
            self.stats.duplicates += 1;
            return (vec![], vec![]);
        }
        let source = format!("solana.ws:{}", note.endpoint);
        let mut pump = Vec::new();
        let mut pools = Vec::new();
        let mut jobs = Vec::new();
        let mut raydium_seen = HashSet::new();
        for item in attributed(&note.logs) {
            match item {
                LogItem::Data { program: Some(p), b64, .. } if self.cfg.pump && p == PUMP_PROGRAM_STR => {
                    match unb64(b64).map(|d| events::decode(&d)) {
                        Some(Ok(Some(ev))) => pump.push(ev),
                        Some(Ok(None)) => {}
                        _ => self.stats.decode_errors += 1,
                    }
                }
                LogItem::Data { program: Some(p), b64, .. } if self.cfg.pumpswap && p == PUMP_AMM_PROGRAM_STR => {
                    if let Some(d) = unb64(b64).filter(|d| d.starts_with(&PUMPSWAP_CREATE_POOL)) {
                        match CreatePoolEvent::decode(&d) {
                            Ok(e) => pools.push(e),
                            Err(_) => self.stats.decode_errors += 1,
                        }
                    }
                }
                LogItem::Truncated => {
                    self.stats.truncated += 1;
                    metrics::counter!("apex_solana_feed_truncated_total").increment(1);
                    if self.cfg.pump {
                        jobs.push(Job { kind: JobKind::TruncatedPump, signature: note.signature.clone(), slot: note.slot, source: source.clone(), observed_at_ns: note.received_ns });
                    }
                }
                ref other if self.cfg.raydium => {
                    if let Some(kind) = raydium_init(other) {
                        if raydium_seen.insert(kind as u8) {
                            jobs.push(Job { kind: JobKind::Raydium(kind), signature: note.signature.clone(), slot: note.slot, source: source.clone(), observed_at_ns: note.received_ns });
                        }
                    }
                }
                _ => {}
            }
        }
        self.stats.events += (pump.len() + pools.len()) as u64;
        let ctx = Ctx {
            tx: &note.signature,
            slot: note.slot,
            source: &source,
            observed_at_ns: note.received_ns,
            age_ms: self.clock.age_ms(note.slot, ms(unix_nanos())),
            commitment: Commitment::Processed,
        };
        let out = self.events_to_output(pump, pools, &ctx);
        self.stats.signals += out.iter().filter(|e| matches!(e, FeedEvent::Signal(_))).count() as u64;
        (out, jobs)
    }

    fn events_to_output(&mut self, pump: Vec<PumpEvent>, pools: Vec<CreatePoolEvent>, ctx: &Ctx<'_>) -> Vec<FeedEvent> {
        let migrated: HashSet<Pubkey> =
            pump.iter().filter_map(|e| if let PumpEvent::Migrated(m) = e { Some(m.pool) } else { None }).collect();
        let mut out = Vec::new();
        for ev in pump {
            match ev {
                PumpEvent::Create(e) => {
                    self.curves.upsert(CurveState::from_create(&e, ctx.slot));
                    out.push(FeedEvent::Signal(launch_signal(&e, ctx)));
                }
                PumpEvent::Trade(t) => {
                    self.curves.apply_trade(&t, ctx.slot);
                    if self.cfg.emit_trades {
                        out.push(FeedEvent::Trade(tick(&t, ctx.slot, ctx.tx, ctx.observed_at_ns)));
                    }
                }
                PumpEvent::Complete(c) => {
                    self.curves.mark_complete(&c.mint);
                    out.push(FeedEvent::Signal(complete_signal(&c, ctx)));
                }
                PumpEvent::Migrated(m) => out.push(FeedEvent::Signal(graduated_signal(&m, ctx))),
            }
        }
        for p in pools {
            // a migration's pool is reported once, as the graduation
            if !migrated.contains(&p.pool) {
                out.push(FeedEvent::Signal(pumpswap_signal(&p, ctx)));
            }
        }
        out
    }

    /// Pump.fun events from a confirmed transaction's inner instructions (self-CPI
    /// event copies), for transactions whose logs were truncated.
    pub fn events_from_tx(&mut self, tx: &serde_json::Value, job: &Job) -> Vec<FeedEvent> {
        let Ok(keys) = crate::launches::account_keys(tx) else { return vec![] };
        let mut pump = Vec::new();
        if let Some(groups) = tx.pointer("/meta/innerInstructions").and_then(serde_json::Value::as_array) {
            for g in groups {
                for ix in g.get("instructions").and_then(serde_json::Value::as_array).into_iter().flatten() {
                    let program = ix.get("programIdIndex").and_then(serde_json::Value::as_u64).and_then(|i| keys.get(i as usize));
                    if program != Some(&PUMP_PROGRAM) {
                        continue;
                    }
                    let Some(data) = ix.get("data").and_then(serde_json::Value::as_str).and_then(|d| bs58::decode(d).into_vec().ok()) else { continue };
                    if data.len() > 16 && data[..8] == EVENT_IX_TAG {
                        if let Ok(Some(ev)) = events::decode(&data[8..]) {
                            pump.push(ev);
                        }
                    }
                }
            }
        }
        let ctx = Ctx {
            tx: &job.signature,
            slot: job.slot,
            source: &job.source,
            observed_at_ns: job.observed_at_ns,
            age_ms: self.clock.age_ms(job.slot, ms(unix_nanos())),
            commitment: Commitment::Confirmed,
        };
        self.events_to_output(pump, vec![], &ctx)
    }

    pub fn slot_age_ms(&self, slot: u64) -> u64 {
        self.clock.age_ms(slot, ms(unix_nanos()))
    }
}

/// Run the feed until cancelled: notifications in, events out. Jobs run on their own
/// tasks so a slow `getTransaction` never delays the next launch.
pub async fn run(
    feed: Arc<parking_lot::Mutex<LaunchFeed>>,
    mut rx: mpsc::Receiver<LogsNote>,
    out: mpsc::Sender<FeedEvent>,
    rpc: Arc<RpcClient>,
    cfg: FeedConfig,
    cancel: CancellationToken,
) {
    loop {
        let note = tokio::select! {
            _ = cancel.cancelled() => return,
            n = rx.recv() => match n { Some(n) => n, None => return },
        };
        let (events, jobs) = feed.lock().handle(&note);
        for e in events {
            if let FeedEvent::Signal(s) = &e {
                metrics::counter!("apex_solana_signals_total", "kind" => s.kind.as_str(), "venue" => s.venue.as_str()).increment(1);
            }
            if out.send(e).await.is_err() {
                return;
            }
        }
        for job in jobs {
            let (feed, out, rpc, cfg) = (feed.clone(), out.clone(), rpc.clone(), cfg.clone());
            tokio::spawn(async move {
                for _ in 0..cfg.resolve_attempts {
                    tokio::time::sleep(Duration::from_millis(cfg.resolve_interval_ms)).await;
                    let tx = match rpc.get_transaction(&job.signature).await {
                        Ok(Some(tx)) => tx,
                        Ok(None) => continue, // not confirmed yet
                        Err(e) => {
                            tracing::debug!(error = %e, sig = %job.signature, "getTransaction failed");
                            continue;
                        }
                    };
                    let events = match job.kind {
                        JobKind::Raydium(kind) => match resolve_raydium(&tx, kind) {
                            Ok(pool) => {
                                let age = feed.lock().slot_age_ms(job.slot);
                                vec![FeedEvent::Signal(raydium_signal(&pool, &job, age))]
                            }
                            Err(e) => {
                                tracing::warn!(error = %e, sig = %job.signature, "raydium pool not resolved");
                                vec![]
                            }
                        },
                        JobKind::TruncatedPump => feed.lock().events_from_tx(&tx, &job),
                    };
                    for e in events {
                        let _ = out.send(e).await;
                    }
                    return;
                }
                metrics::counter!("apex_solana_feed_jobs_abandoned_total").increment(1);
            });
        }
    }
}
