//! `SolanaAdapter`: the `ChainAdapter` implementation.
//!
//! Routing: Pump.fun curves that follow the standard pricing (SOL-quoted, not
//! mayhem, not complete) are priced locally from the curve cache and traded with
//! direct `buy`/`sell` instructions, with no RPC round trip before signing.
//! Everything else goes through Jupiter.

use crate::config::SolanaConfig;
use crate::consts::{LAMPORTS_PER_SIGNATURE, PUMP_PROGRAM_STR, TOKEN_2022_PROGRAM, TOKEN_PROGRAM, WSOL_MINT};
use crate::feed::{CurveCache, FeedEvent, LaunchFeed};
use crate::jito::{tip_ix, JitoClient};
use crate::jupiter::{JupiterClient, QuoteOptions};
use crate::logs::program_data;
use crate::pumpfun::accounts::{BondingCurve, FeeConfig, Global};
use crate::pumpfun::curve::{quote_buy, quote_sell, CurveState, FeeSchedule};
use crate::pumpfun::events::TradeEvent;
use crate::pumpfun::{self, ix as pump_ix};
use crate::rpc::{RpcClient, RpcConfig, RpcEndpoint, SimOptions};
use crate::services::{BlockhashCache, PriorityFeeOracle};
use crate::spl::{parse_mint, parse_token_account, MintInfo};
use crate::tx::{build_and_sign, build_unsigned, close_account, create_ata_idempotent, parse_lookup_table, parse_nonce, set_compute_unit_limit, set_compute_unit_price, Recent};
use crate::ws::{run_endpoint, WsConfig, WsEndpoint};
use apex_core::adapter::{AdapterError, ChainAdapter};
use apex_core::chain::{Chain, Venue};
use apex_core::order::{
    BroadcastReceipt, Expiry, Holding, Holdings, OrderIntent, OrderStatus, PathResult, PreparedOrder, Quote, QuoteRequest,
    QuoteRoute, RoundTripSim, Side, SimOutcome,
};
use apex_core::time::unix_nanos;
use async_trait::async_trait;
use parking_lot::{Mutex, RwLock};
use solana_address::Address as Pubkey;
use solana_hash::Hash;
use solana_instruction::Instruction;
use solana_keypair::Keypair;
use solana_message::AddressLookupTableAccount;
use solana_signer::Signer;
use std::collections::HashMap;
use std::str::FromStr;
use std::sync::Arc;
use std::time::{Duration, Instant};
use tokio::sync::mpsc;
use tokio::task::JoinHandle;
use tokio_util::sync::CancellationToken;

fn pk(s: &str) -> Result<Pubkey, AdapterError> {
    Pubkey::from_str(s).map_err(|_| AdapterError::Invalid(format!("invalid address {s:?}")))
}

fn rpc_err(e: crate::rpc::RpcError) -> AdapterError {
    AdapterError::Rpc(e.to_string())
}

/// Load the trading wallet: `APEX_SOLANA_KEYPAIR_B58`, then `keypair_path`.
pub fn load_wallet(cfg: &SolanaConfig) -> Result<Option<Keypair>, AdapterError> {
    if let Ok(b58) = std::env::var("APEX_SOLANA_KEYPAIR_B58") {
        let bytes = bs58::decode(b58.trim()).into_vec().map_err(|_| AdapterError::Invalid("APEX_SOLANA_KEYPAIR_B58 is not base58".into()))?;
        return Keypair::try_from(bytes.as_slice()).map(Some).map_err(|e| AdapterError::Invalid(format!("keypair: {e}")));
    }
    if let Some(path) = &cfg.keypair_path {
        let text = std::fs::read_to_string(path).map_err(|e| AdapterError::Invalid(format!("reading {path}: {e}")))?;
        let bytes: Vec<u8> = serde_json::from_str(&text).map_err(|e| AdapterError::Invalid(format!("{path}: {e}")))?;
        return Keypair::try_from(bytes.as_slice()).map(Some).map_err(|e| AdapterError::Invalid(format!("keypair: {e}")));
    }
    Ok(None)
}

#[derive(Debug, Clone)]
enum Route {
    Pump(CurveState),
    Jupiter,
}

/// Per-order preparation options beyond the cross-chain `OrderIntent`.
#[derive(Debug, Clone, Default)]
pub struct PrepareOptions {
    /// Build on a durable nonce instead of a recent blockhash (safe fee escalation).
    pub nonce_account: Option<Pubkey>,
    /// Close the token account after a full sell (recovers its rent).
    pub close_token_account: bool,
}

pub struct SolanaAdapter {
    cfg: SolanaConfig,
    wallet: Arc<Keypair>,
    wallet_is_ephemeral: bool,
    rpc: Arc<RpcClient>,
    jito: Option<Arc<JitoClient>>,
    jupiter: Arc<JupiterClient>,
    blockhash: Arc<BlockhashCache>,
    fees: Arc<PriorityFeeOracle>,
    curves: Arc<CurveCache>,
    global: RwLock<Option<Global>>,
    fee_schedule: RwLock<FeeSchedule>,
    alts: RwLock<HashMap<Pubkey, AddressLookupTableAccount>>,
    /// Dry-run fills: signature -> simulated outcome.
    paper: Mutex<HashMap<String, SimOutcome>>,
    simulation_payer: RwLock<Option<Pubkey>>,
}

impl SolanaAdapter {
    pub fn new(cfg: SolanaConfig, wallet: Option<Keypair>) -> Result<Self, AdapterError> {
        crate::ensure_crypto_provider();
        let wallet_is_ephemeral = wallet.is_none();
        if wallet_is_ephemeral && !cfg.dry_run {
            return Err(AdapterError::Invalid("live mode needs a wallet (APEX_SOLANA_KEYPAIR_B58 or keypair_path)".into()));
        }
        let rpc = RpcClient::new(
            cfg.rpc.iter().map(|e| RpcEndpoint { label: e.label.clone(), url: e.url.clone() }).collect(),
            RpcConfig { timeout: Duration::from_millis(cfg.rpc_timeout_ms), hedge_after: Duration::from_millis(cfg.hedge_after_ms) },
        )
        .map_err(rpc_err)?;
        let jito = match &cfg.jito {
            Some(j) => Some(Arc::new(JitoClient::new(j.clone()).map_err(|e| AdapterError::Invalid(e.to_string()))?)),
            None => None,
        };
        let jupiter = Arc::new(JupiterClient::new(cfg.jupiter.clone()).map_err(|e| AdapterError::Invalid(e.to_string()))?);
        Ok(Self {
            curves: Arc::new(CurveCache::new(cfg.feed.curve_cache_capacity)),
            wallet: Arc::new(wallet.unwrap_or_else(Keypair::new)),
            wallet_is_ephemeral,
            rpc: Arc::new(rpc),
            jito,
            jupiter,
            blockhash: Arc::new(BlockhashCache::new()),
            fees: Arc::new(PriorityFeeOracle::new()),
            global: RwLock::new(None),
            fee_schedule: RwLock::new(FeeSchedule::observed_default()),
            alts: RwLock::new(HashMap::new()),
            paper: Mutex::new(HashMap::new()),
            simulation_payer: RwLock::new(cfg.simulation_payer.as_deref().and_then(|p| Pubkey::from_str(p).ok())),
            cfg,
        })
    }

    pub fn wallet(&self) -> Pubkey {
        self.wallet.pubkey()
    }

    pub fn rpc(&self) -> &Arc<RpcClient> {
        &self.rpc
    }

    pub fn curves(&self) -> &Arc<CurveCache> {
        &self.curves
    }

    pub fn is_dry_run(&self) -> bool {
        self.cfg.dry_run
    }

    /// Load Pump.fun's `Global` and fee config (needed for fee recipients and rates).
    pub async fn load_pump_state(&self) -> Result<(), AdapterError> {
        let (_, accs) = self.rpc.get_multiple_accounts(&[*pumpfun::GLOBAL, *pumpfun::FEE_CONFIG], "confirmed").await.map_err(rpc_err)?;
        let global = accs[0].as_ref().ok_or_else(|| AdapterError::Rpc("Pump.fun Global account missing".into()))?;
        *self.global.write() = Some(Global::decode(&global.data).map_err(|e| AdapterError::Other(format!("Global: {e}")))?);
        if let Some(fc) = &accs[1] {
            let fc = FeeConfig::decode(&fc.data).map_err(|e| AdapterError::Other(format!("FeeConfig: {e}")))?;
            *self.fee_schedule.write() = FeeSchedule::from_config(&fc);
        }
        Ok(())
    }

    /// Start background refreshers (blockhash, priority fees, Pump.fun state, Jito tip
    /// accounts). Call once before trading.
    pub async fn start(self: &Arc<Self>, cancel: CancellationToken) -> Result<Vec<JoinHandle<()>>, AdapterError> {
        self.blockhash.refresh(&self.rpc).await.map_err(rpc_err)?;
        self.load_pump_state().await?;
        let hot: Vec<Pubkey> = self.global.read().as_ref().map(|g| g.normal_fee_recipients()).unwrap_or_default();
        let _ = self.fees.refresh(&self.rpc, &hot).await;
        if let Some(j) = &self.jito {
            if let Err(e) = j.refresh_tip_accounts().await {
                tracing::warn!(error = %e, "Jito tip accounts not refreshed; using built-in list");
            }
        }
        let mut handles = vec![
            self.blockhash.spawn(self.rpc.clone(), Duration::from_millis(self.cfg.blockhash_refresh_ms), cancel.clone()),
            self.fees.spawn(self.rpc.clone(), hot, Duration::from_millis(self.cfg.fees.refresh_ms), cancel.clone()),
        ];
        let me = self.clone();
        let c = cancel.clone();
        handles.push(tokio::spawn(async move {
            let mut t = tokio::time::interval(Duration::from_secs(60));
            t.tick().await;
            loop {
                tokio::select! {
                    _ = c.cancelled() => return,
                    _ = t.tick() => { if let Err(e) = me.load_pump_state().await { tracing::warn!(error = %e, "pump state refresh failed"); } }
                }
            }
        }));
        Ok(handles)
    }

    /// Start the launch feed: one WebSocket task per endpoint plus the decoder.
    pub fn spawn_launch_feed(&self, out: mpsc::Sender<FeedEvent>, cancel: CancellationToken) -> Vec<JoinHandle<()>> {
        let (tx, rx) = mpsc::channel(8192);
        let programs = self.cfg.feed.programs();
        let ws_cfg = WsConfig { commitment: self.cfg.feed_commitment.clone(), ..WsConfig::default() };
        let mut handles: Vec<JoinHandle<()>> = self
            .cfg
            .ws
            .iter()
            .map(|e| {
                tokio::spawn(run_endpoint(
                    WsEndpoint { label: e.label.clone(), url: e.url.clone() },
                    programs.clone(),
                    ws_cfg.clone(),
                    tx.clone(),
                    cancel.clone(),
                ))
            })
            .collect();
        let feed = Arc::new(Mutex::new(LaunchFeed::new(self.cfg.feed.clone(), self.curves.clone())));
        handles.push(tokio::spawn(crate::feed::run(feed, rx, out, self.rpc.clone(), self.cfg.feed.clone(), cancel)));
        handles
    }

    /// Current curve state: the cache, or the chain if the curve is not cached.
    pub async fn curve(&self, mint: &Pubkey) -> Result<CurveState, AdapterError> {
        if let Some(c) = self.curves.get(mint) {
            return Ok(c);
        }
        self.fetch_curve(mint).await
    }

    /// Fresh curve state from the chain (bonding curve + mint owner for the token program).
    pub async fn fetch_curve(&self, mint: &Pubkey) -> Result<CurveState, AdapterError> {
        let bc = pumpfun::bonding_curve(mint);
        let (slot, accs) = self.rpc.get_multiple_accounts(&[bc, *mint], "processed").await.map_err(rpc_err)?;
        let curve = accs[0].as_ref().ok_or_else(|| AdapterError::NoLiquidity(format!("{mint} has no Pump.fun bonding curve")))?;
        let mint_acc = accs[1].as_ref().ok_or_else(|| AdapterError::Invalid(format!("mint {mint} not found")))?;
        let decoded = BondingCurve::decode(&curve.data).map_err(|e| AdapterError::Other(format!("bonding curve: {e}")))?;
        let state = CurveState::from_account(*mint, bc, mint_acc.owner, &decoded, slot);
        self.curves.upsert(state.clone());
        Ok(state)
    }

    pub async fn mint_info(&self, mint: &Pubkey) -> Result<MintInfo, AdapterError> {
        let (_, acc) = self.rpc.get_account(mint, "confirmed").await.map_err(rpc_err)?;
        let acc = acc.ok_or_else(|| AdapterError::Invalid(format!("mint {mint} not found")))?;
        parse_mint(&acc.owner, &acc.data).map_err(|e| AdapterError::Other(format!("mint: {e}")))
    }

    fn fee_recipient(&self, mayhem: bool) -> Result<Pubkey, AdapterError> {
        let g = self.global.read();
        let g = g.as_ref().ok_or_else(|| AdapterError::Other("Pump.fun state not loaded (call start)".into()))?;
        let list = if mayhem { g.mayhem_fee_recipients() } else { g.normal_fee_recipients() };
        list.get(fastrand::usize(..list.len().max(1))).copied().ok_or_else(|| AdapterError::Other("no fee recipients".into()))
    }

    fn buyback_recipient(&self) -> Result<Pubkey, AdapterError> {
        let g = self.global.read();
        let list = g.as_ref().map(Global::buyback_recipients).unwrap_or_default();
        list.get(fastrand::usize(..list.len().max(1))).copied().ok_or_else(|| AdapterError::Other("no buyback fee recipients in Global".into()))
    }

    fn trade_accounts(&self, c: &CurveState, user: Pubkey) -> Result<pump_ix::TradeAccounts, AdapterError> {
        Ok(pump_ix::TradeAccounts::derive(
            c.mint,
            c.bonding_curve,
            c.creator,
            c.token_program,
            user,
            self.fee_recipient(c.mayhem)?,
            self.buyback_recipient()?,
        ))
    }

    /// Pump.fun direct when the token is on a standard curve; Jupiter when it is
    /// definitely not (no curve, or non-standard pricing). Transport errors are
    /// returned, never turned into a reroute: a seconds-old token has no aggregator
    /// route, so misrouting would report a false "no liquidity".
    async fn route(&self, token: &Pubkey, hint: Option<Venue>) -> Result<Route, AdapterError> {
        if hint == Some(Venue::Jupiter) {
            return Ok(Route::Jupiter);
        }
        match self.curve(token).await {
            Ok(c) if c.check_quotable().is_ok() => Ok(Route::Pump(c)),
            Ok(_) | Err(AdapterError::NoLiquidity(_)) => Ok(Route::Jupiter),
            Err(e) => Err(e),
        }
    }

    async fn lookup_tables(&self, keys: &[Pubkey]) -> Result<Vec<AddressLookupTableAccount>, AdapterError> {
        let missing: Vec<Pubkey> = keys.iter().filter(|k| !self.alts.read().contains_key(*k)).copied().collect();
        if !missing.is_empty() {
            let (_, accs) = self.rpc.get_multiple_accounts(&missing, "confirmed").await.map_err(rpc_err)?;
            let mut w = self.alts.write();
            for (k, a) in missing.iter().zip(accs) {
                if let Some(t) = a.and_then(|a| parse_lookup_table(*k, &a.data)) {
                    w.insert(*k, t);
                }
            }
        }
        let r = self.alts.read();
        Ok(keys.iter().filter_map(|k| r.get(k).cloned()).collect())
    }

    fn recent(&self) -> Result<Recent, AdapterError> {
        let b = self
            .blockhash
            .get(Duration::from_millis(self.cfg.blockhash_max_age_ms))
            .ok_or_else(|| AdapterError::Rpc("no fresh blockhash (is the adapter started?)".into()))?;
        Ok(Recent::Blockhash { hash: b.hash, last_valid_block_height: b.last_valid_block_height })
    }

    async fn recent_for(&self, opts: &PrepareOptions) -> Result<Recent, AdapterError> {
        match opts.nonce_account {
            None => self.recent(),
            Some(account) => {
                let (_, acc) = self.rpc.get_account(&account, "confirmed").await.map_err(rpc_err)?;
                let n = acc.and_then(|a| parse_nonce(&a.data)).ok_or_else(|| AdapterError::Invalid(format!("{account} is not a nonce account")))?;
                if n.authority != self.wallet.pubkey() {
                    return Err(AdapterError::Invalid("nonce authority is not the trading wallet".into()));
                }
                Ok(Recent::Nonce { account, authority: n.authority, value: n.nonce })
            }
        }
    }

    fn budget(&self, cu: u32, intent: &OrderIntent) -> (Vec<Instruction>, u64) {
        let p = &intent.policy;
        let percentile = if p.priority_fee_percentile == 0 { self.cfg.fees.percentile } else { p.priority_fee_percentile };
        let min = p.min_priority_fee.max(self.cfg.fees.min_micro_lamports);
        let max = p.max_priority_fee.min(self.cfg.fees.max_micro_lamports).max(min);
        let price = self.fees.price(percentile, min, max);
        let cu = p.compute_unit_limit.unwrap_or(cu);
        let fee = LAMPORTS_PER_SIGNATURE + (cu as u128 * price as u128).div_ceil(1_000_000) as u64;
        (vec![set_compute_unit_limit(cu), set_compute_unit_price(price)], fee)
    }

    /// Build and sign an order (see [`ChainAdapter::prepare`]) with Solana-specific
    /// options such as a durable nonce.
    pub async fn prepare_with(&self, intent: &OrderIntent, opts: &PrepareOptions) -> Result<PreparedOrder, AdapterError> {
        if intent.chain != Chain::Solana {
            return Err(AdapterError::Invalid("not a Solana order".into()));
        }
        let token = pk(&intent.token)?;
        let (user, signs) = self.identity();
        let amount = u64::try_from(intent.amount_in).map_err(|_| AdapterError::Invalid("amount exceeds u64".into()))?;
        let route = self.route(&token, intent.venue_hint).await?;
        let quote = self.quote_route(&route, intent.side, &token, amount, intent.max_slippage_bps).await?;
        let (mut ixs, fee_estimate, alts) = match &route {
            Route::Pump(c) => {
                let acc = self.trade_accounts(c, user)?;
                match intent.side {
                    Side::Buy => {
                        let (mut v, fee) = self.budget(self.cfg.compute_units.pump_buy, intent);
                        let tokens = u64::try_from(quote.amount_out).unwrap_or(u64::MAX);
                        let max_cost = (quote.amount_in as u128 * (10_000 + intent.max_slippage_bps as u128)).div_ceil(10_000) as u64;
                        v.push(create_ata_idempotent(&user, &user, &token, &c.token_program));
                        v.push(pump_ix::buy(&acc, tokens, max_cost, false));
                        (v, fee, vec![])
                    }
                    Side::Sell => {
                        let (mut v, fee) = self.budget(self.cfg.compute_units.pump_sell, intent);
                        let min_out = intent.min_out.map(|m| m as u64).unwrap_or(quote.min_out as u64);
                        v.push(pump_ix::sell(&acc, amount, min_out));
                        if opts.close_token_account {
                            v.push(close_account(&acc.user_ata, &user, &user, &c.token_program));
                        }
                        (v, fee, vec![])
                    }
                }
            }
            Route::Jupiter => {
                let (input, output) = match intent.side {
                    Side::Buy => (WSOL_MINT, token),
                    Side::Sell => (token, WSOL_MINT),
                };
                let q = self
                    .jupiter
                    .quote(&input, &output, amount, intent.max_slippage_bps, &QuoteOptions { restrict_intermediate_tokens: true, ..Default::default() })
                    .await
                    .map_err(|e| AdapterError::NoLiquidity(e.to_string()))?;
                let sw = self.jupiter.swap_instructions(&q, &user).await.map_err(|e| AdapterError::Rpc(e.to_string()))?;
                let (mut v, fee) = self.budget(self.cfg.compute_units.jupiter, intent);
                v.extend(sw.instructions());
                (v, fee, self.lookup_tables(&sw.lookup_tables).await?)
            }
        };
        let tip = intent.policy.tip.unwrap_or(0);
        if tip > 0 {
            let jito = self.jito.as_ref().ok_or_else(|| AdapterError::Invalid("tip requested but Jito is not configured".into()))?;
            ixs.push(tip_ix(&user, &jito.tip_account(), tip));
        }
        let recent = self.recent_for(opts).await?;
        let (built, signature) = if signs {
            let b = build_and_sign(&self.wallet, ixs, &alts, &recent, &[]).map_err(|e| AdapterError::Invalid(e.to_string()))?;
            let sig = b.signature.to_string();
            (b, sig)
        } else {
            let b = build_unsigned(&user, ixs, &alts, &recent).map_err(|e| AdapterError::Invalid(e.to_string()))?;
            (b, format!("paper-{}", intent.order_id))
        };
        Ok(PreparedOrder {
            order_id: intent.order_id.clone(),
            chain: Chain::Solana,
            signatures: vec![signature],
            wire: vec![built.bytes],
            expiry: built.expiry,
            quote,
            fee_estimate,
            tip,
            use_bundle: intent.policy.use_bundle,
            prepared_at_ns: unix_nanos(),
        })
    }

    async fn quote_route(&self, route: &Route, side: Side, token: &Pubkey, amount: u64, slippage_bps: u32) -> Result<Quote, AdapterError> {
        match route {
            Route::Pump(c) => {
                let rates = self.fee_schedule.read().rates(c);
                let (amount_out, min_out, venue_fee, impact) = match side {
                    Side::Buy => {
                        let q = quote_buy(c, rates, amount, slippage_bps).map_err(|e| AdapterError::NoLiquidity(e.to_string()))?;
                        (q.tokens_out as u128, q.tokens_out as u128, (q.protocol_fee + q.creator_fee) as u128, q.price_impact_bps)
                    }
                    Side::Sell => {
                        let q = quote_sell(c, rates, amount, slippage_bps).map_err(|e| AdapterError::NoLiquidity(e.to_string()))?;
                        (q.sol_net as u128, q.min_sol_output as u128, (q.protocol_fee + q.creator_fee) as u128, q.price_impact_bps)
                    }
                };
                Ok(Quote {
                    route: QuoteRoute::Direct { venue: Venue::PumpFun },
                    side,
                    token: token.to_string(),
                    amount_in: amount as u128,
                    amount_out,
                    min_out,
                    venue_fee,
                    price_impact_bps: impact,
                    quoted_at_ns: unix_nanos(),
                    context_slot: Some(c.slot),
                })
            }
            Route::Jupiter => {
                let (input, output) = if side == Side::Buy { (WSOL_MINT, *token) } else { (*token, WSOL_MINT) };
                let q = self
                    .jupiter
                    .quote(&input, &output, amount, slippage_bps, &QuoteOptions { restrict_intermediate_tokens: true, ..Default::default() })
                    .await
                    .map_err(|e| AdapterError::NoLiquidity(e.to_string()))?;
                Ok(Quote {
                    route: QuoteRoute::Aggregator { name: format!("jupiter:{}", q.labels.join(">")) },
                    side,
                    token: token.to_string(),
                    amount_in: q.in_amount as u128,
                    amount_out: q.out_amount as u128,
                    min_out: q.other_amount_threshold as u128,
                    venue_fee: 0,
                    price_impact_bps: (q.price_impact_pct * 10_000.0).round() as u32,
                    quoted_at_ns: unix_nanos(),
                    context_slot: q.context_slot,
                })
            }
        }
    }

    /// Who trades: the wallet, or (paper mode with an ephemeral wallet) the funded
    /// simulation payer, whose orders are built unsigned and only ever simulated.
    fn identity(&self) -> (Pubkey, bool) {
        if self.cfg.dry_run && self.wallet_is_ephemeral {
            if let Some(p) = *self.simulation_payer.read() {
                return (p, false);
            }
        }
        (self.wallet.pubkey(), true)
    }

    /// Set the funded account used as fee payer for simulations (paper trading).
    pub fn set_simulation_payer(&self, payer: Option<Pubkey>) {
        *self.simulation_payer.write() = payer;
    }

    /// The fee payer for simulations: `simulation_payer`, else the trading wallet.
    fn sim_payer(&self) -> Result<Pubkey, AdapterError> {
        match (*self.simulation_payer.read(), self.wallet_is_ephemeral) {
            (Some(p), _) => Ok(p),
            (None, false) => Ok(self.wallet.pubkey()),
            (None, true) => Err(AdapterError::Unsupported("simulation needs a funded payer: set solana.simulation_payer".into())),
        }
    }

    /// Simulate an unsigned transaction for `payer` (signatures are not verified).
    async fn simulate_unsigned(&self, payer: &Pubkey, ixs: Vec<Instruction>, alts: &[AddressLookupTableAccount]) -> Result<crate::rpc::SimResponse, AdapterError> {
        use solana_message::{v0, VersionedMessage};
        use solana_transaction::versioned::VersionedTransaction;
        let msg = v0::Message::try_compile(payer, &ixs, alts, Hash::default()).map_err(|e| AdapterError::Invalid(e.to_string()))?;
        let tx = VersionedTransaction { signatures: vec![Default::default(); msg.header.num_required_signatures as usize], message: VersionedMessage::V0(msg) };
        let bytes = wincode::serialize(&tx).map_err(|e| AdapterError::Invalid(e.to_string()))?;
        if bytes.len() > crate::consts::MAX_TX_SIZE {
            return Err(AdapterError::Unsupported(format!("round trip needs {} bytes, over the transaction limit", bytes.len())));
        }
        self.rpc
            .simulate(&bytes, &SimOptions { sig_verify: false, replace_recent_blockhash: true, accounts: vec![], inner_instructions: false }, "processed")
            .await
            .map_err(rpc_err)
    }

    /// Advance a durable nonce: invalidates every unsent or pending transaction built
    /// on it (the executor's cancel for fee-escalated orders).
    pub async fn cancel_nonce(&self, nonce_account: &Pubkey) -> Result<String, AdapterError> {
        let recent = self.recent()?;
        let ix = crate::tx::advance_nonce(nonce_account, &self.wallet.pubkey());
        let built = build_and_sign(&self.wallet, vec![set_compute_unit_limit(10_000), set_compute_unit_price(self.cfg.fees.max_micro_lamports / 10), ix], &[], &recent, &[])
            .map_err(|e| AdapterError::Invalid(e.to_string()))?;
        if self.cfg.dry_run {
            return Ok(built.signature.to_string());
        }
        self.rpc.send_transaction_all(&built.bytes).await;
        Ok(built.signature.to_string())
    }
}

fn instruction_error_index(err: &serde_json::Value) -> Option<usize> {
    err.get("InstructionError")?.as_array()?.first()?.as_u64().map(|i| i as usize)
}

#[async_trait]
impl ChainAdapter for SolanaAdapter {
    fn chain(&self) -> Chain {
        Chain::Solana
    }

    async fn quote(&self, req: &QuoteRequest) -> Result<Quote, AdapterError> {
        let token = pk(&req.token)?;
        let amount = u64::try_from(req.amount_in).map_err(|_| AdapterError::Invalid("amount exceeds u64".into()))?;
        let route = self.route(&token, req.venue_hint).await?;
        self.quote_route(&route, req.side, &token, amount, req.slippage_bps).await
    }

    async fn prepare(&self, intent: &OrderIntent) -> Result<PreparedOrder, AdapterError> {
        self.prepare_with(intent, &PrepareOptions::default()).await
    }

    async fn simulate(&self, order: &PreparedOrder) -> Result<SimOutcome, AdapterError> {
        let tx = order.wire.first().ok_or_else(|| AdapterError::Invalid("order has no transaction".into()))?;
        let r = self
            .rpc
            .simulate(tx, &SimOptions { sig_verify: false, replace_recent_blockhash: true, ..Default::default() }, "processed")
            .await
            .map_err(rpc_err)?;
        Ok(SimOutcome { success: r.err.is_none(), error: r.err.map(|e| e.to_string()), units_consumed: r.units_consumed, slot: r.slot, logs: r.logs })
    }

    async fn simulate_round_trip(&self, token: &str, quote_amount: u128) -> Result<RoundTripSim, AdapterError> {
        let mint = pk(token)?;
        let lamports = u64::try_from(quote_amount).map_err(|_| AdapterError::Invalid("amount exceeds u64".into()))?;
        let payer = self.sim_payer()?;
        // A fresh read: the round trip must reflect the curve as it is now. A curve the
        // feed has just seen launch may not be visible on the RPC node yet (it can lag
        // the WebSocket node by a slot or two), so retry briefly before giving up.
        let seen_by_feed = self.curves.get(&mint).is_some();
        let mut curve = None;
        for attempt in 0..if seen_by_feed { 5 } else { 1 } {
            match self.fetch_curve(&mint).await {
                Ok(c) => {
                    curve = Some(c);
                    break;
                }
                Err(AdapterError::NoLiquidity(_)) if seen_by_feed => tokio::time::sleep(Duration::from_millis(200 * (attempt + 1))).await,
                Err(AdapterError::NoLiquidity(_)) => break,
                Err(e) => return Err(e),
            }
        }
        let Some(c) = curve.filter(|c| c.check_quotable().is_ok()) else {
            return Err(AdapterError::Unsupported(
                "round trip simulation is implemented for standard Pump.fun curves; route this token's check through the Rug Oracle's static mint analysis".into(),
            ));
        };
        let rates = self.fee_schedule.read().rates(&c);
        let q = quote_buy(&c, rates, lamports, 5_000).map_err(|e| AdapterError::NoLiquidity(e.to_string()))?;
        let acc = self.trade_accounts(&c, payer)?;
        let ixs = vec![
            set_compute_unit_limit(self.cfg.compute_units.round_trip),
            create_ata_idempotent(&payer, &payer, &mint, &c.token_program),
            pump_ix::buy(&acc, q.tokens_out, q.max_sol_cost, false),
            pump_ix::sell(&acc, q.tokens_out, 0),
        ];
        const BUY_IX: usize = 2;
        const SELL_IX: usize = 3;
        let r = self.simulate_unsigned(&payer, ixs, &[]).await?;
        let trades: Vec<TradeEvent> = program_data(&r.logs, PUMP_PROGRAM_STR).filter_map(|d| TradeEvent::decode(&d).ok()).collect();
        let buy = trades.iter().find(|t| t.is_buy && t.mint == mint);
        let sell = trades.iter().find(|t| !t.is_buy && t.mint == mint);
        match (&r.err, buy, sell) {
            (None, Some(b), Some(s)) => {
                let quote_in = (b.sol_amount + b.fee + b.creator_fee) as u128;
                let quote_back = s.sol_amount.saturating_sub(s.fee + s.creator_fee) as u128;
                Ok(RoundTripSim {
                    token: token.to_owned(),
                    method: "pumpfun_direct".into(),
                    quote_in,
                    tokens_bought: b.token_amount as u128,
                    quote_back,
                    round_trip_loss_bps: RoundTripSim::loss_bps(quote_in, quote_back),
                    sell_ok: true,
                    error: None,
                    units_consumed: r.units_consumed,
                    slot: r.slot,
                })
            }
            (Some(err), b, _) => {
                let failed_at = instruction_error_index(err);
                if failed_at == Some(SELL_IX) {
                    // bought fine, could not sell: the defining honeypot signal
                    Ok(RoundTripSim {
                        token: token.to_owned(),
                        method: "pumpfun_direct".into(),
                        quote_in: b.map(|b| (b.sol_amount + b.fee + b.creator_fee) as u128).unwrap_or(lamports as u128),
                        tokens_bought: b.map(|b| b.token_amount as u128).unwrap_or(0),
                        quote_back: 0,
                        round_trip_loss_bps: 10_000,
                        sell_ok: false,
                        error: Some(err.to_string()),
                        units_consumed: r.units_consumed,
                        slot: r.slot,
                    })
                } else if failed_at == Some(BUY_IX) || failed_at == Some(1) {
                    Err(AdapterError::Simulation(format!("buy leg failed: {err} | {}", r.logs.iter().rev().take(3).cloned().collect::<Vec<_>>().join(" / "))))
                } else {
                    Err(AdapterError::Simulation(format!("{err}")))
                }
            }
            (None, _, _) => Err(AdapterError::Other("simulation succeeded but trade events were not found in the logs".into())),
        }
    }

    async fn broadcast(&self, order: &PreparedOrder) -> Result<BroadcastReceipt, AdapterError> {
        let tx = order.wire.first().ok_or_else(|| AdapterError::Invalid("order has no transaction".into()))?;
        let sent_at_ns = unix_nanos();
        if self.cfg.dry_run {
            // Paper mode: the only difference from live is here.
            let started = Instant::now();
            let sim = self.simulate(order).await?;
            let sig = order.signatures[0].clone();
            let detail = if sim.success { sig.clone() } else { format!("simulated failure: {}", sim.error.clone().unwrap_or_default()) };
            self.paper.lock().insert(sig, sim);
            return Ok(BroadcastReceipt {
                order_id: order.order_id.clone(),
                chain: Chain::Solana,
                signatures: order.signatures.clone(),
                bundle_id: None,
                expiry: order.expiry.clone(),
                paths: vec![PathResult { path: "dry_run".into(), ok: true, detail, latency_us: started.elapsed().as_micros() as u64 }],
                sent_at_ns,
            });
        }
        let mut paths = Vec::new();
        let mut bundle_id = None;
        if order.use_bundle {
            // Revert protection: only the bundle path, so a failing transaction cannot
            // land through a plain RPC send.
            let jito = self.jito.as_ref().ok_or_else(|| AdapterError::Invalid("bundle requested but Jito is not configured".into()))?;
            let started = Instant::now();
            for (engine, r) in jito.send_bundle(&order.wire).await {
                let ok = r.is_ok();
                if let Ok(id) = &r {
                    bundle_id.get_or_insert_with(|| id.clone());
                }
                paths.push(PathResult { path: format!("jito_bundle:{engine}"), ok, detail: r.unwrap_or_else(|e| e.to_string()), latency_us: started.elapsed().as_micros() as u64 });
            }
        } else {
            let rpc_send = self.rpc.send_transaction_all(tx);
            let jito_send = async {
                match &self.jito {
                    Some(j) => j.send_transaction(tx, false).await,
                    None => vec![],
                }
            };
            let started = Instant::now();
            let (rpc_results, jito_results) = tokio::join!(rpc_send, jito_send);
            for r in rpc_results {
                paths.push(PathResult {
                    path: format!("rpc:{}", r.endpoint),
                    ok: r.result.is_ok(),
                    detail: r.result.unwrap_or_else(|e| e.to_string()),
                    latency_us: r.latency.as_micros() as u64,
                });
            }
            for (engine, r) in jito_results {
                paths.push(PathResult { path: format!("jito_tx:{engine}"), ok: r.is_ok(), detail: r.unwrap_or_else(|e| e.to_string()), latency_us: started.elapsed().as_micros() as u64 });
            }
        }
        for p in &paths {
            metrics::counter!("apex_solana_broadcast_total", "path" => p.path.clone(), "ok" => if p.ok { "true" } else { "false" }).increment(1);
        }
        Ok(BroadcastReceipt {
            order_id: order.order_id.clone(),
            chain: Chain::Solana,
            signatures: order.signatures.clone(),
            bundle_id,
            expiry: order.expiry.clone(),
            paths,
            sent_at_ns,
        })
    }

    async fn status(&self, receipt: &BroadcastReceipt) -> Result<OrderStatus, AdapterError> {
        if receipt.paths.iter().any(|p| p.path == "dry_run") {
            let sig = &receipt.signatures[0];
            return Ok(match self.paper.lock().get(sig) {
                Some(sim) => OrderStatus::Landed { signature: sig.clone(), slot: sim.slot, success: sim.success, error: sim.error.clone() },
                None => OrderStatus::Expired,
            });
        }
        let landed = |statuses: Vec<Option<crate::rpc::SigStatus>>| {
            receipt.signatures.iter().zip(statuses).find_map(|(sig, st)| {
                st.map(|s| OrderStatus::Landed { signature: sig.clone(), slot: s.slot, success: s.err.is_none(), error: s.err.map(|e| e.to_string()) })
            })
        };
        if let Some(l) = landed(self.rpc.get_signature_statuses(&receipt.signatures).await.map_err(rpc_err)?) {
            return Ok(l);
        }
        let expired = match &receipt.expiry {
            Expiry::BlockHeight { last_valid } => self.rpc.get_block_height("confirmed").await.map_err(rpc_err)? > *last_valid,
            Expiry::DurableNonce { account, nonce } => {
                let (_, acc) = self.rpc.get_account(&pk(account)?, "confirmed").await.map_err(rpc_err)?;
                acc.and_then(|a| parse_nonce(&a.data)).is_none_or(|n| n.nonce.to_string() != *nonce)
            }
        };
        if !expired {
            return Ok(OrderStatus::Pending);
        }
        // It may have landed between the two reads: check once more before calling it.
        Ok(landed(self.rpc.get_signature_statuses(&receipt.signatures).await.map_err(rpc_err)?).unwrap_or(OrderStatus::Expired))
    }

    async fn holdings(&self, owner: &str) -> Result<Holdings, AdapterError> {
        let owner_pk = pk(owner)?;
        let native = self.rpc.get_balance(&owner_pk, "confirmed").await.map_err(rpc_err)?;
        let mut tokens = Vec::new();
        let mut slot = 0;
        for program in [TOKEN_PROGRAM, TOKEN_2022_PROGRAM] {
            let (s, accs) = self.rpc.get_token_accounts_by_owner(&owner_pk, &program).await.map_err(rpc_err)?;
            slot = slot.max(s);
            for (key, acc) in accs {
                if let Ok(t) = parse_token_account(&acc.data) {
                    if t.amount > 0 {
                        tokens.push(Holding { token: t.mint.to_string(), account: key.to_string(), amount: t.amount as u128, program: program.to_string(), frozen: t.frozen });
                    }
                }
            }
        }
        Ok(Holdings { owner: owner.to_owned(), native: native as u128, tokens, slot })
    }
}
