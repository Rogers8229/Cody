//! Live mainnet validation. Read-only: subscribes, reads accounts and *simulates*;
//! never broadcasts. Runs only with `APEX_LIVE_SOLANA=1`:
//!
//! ```text
//! APEX_LIVE_SOLANA=1 cargo test -p apex-solana --test live_mainnet -- --nocapture
//! ```
//!
//! Override endpoints with `APEX_SOLANA_RPC` / `APEX_SOLANA_WS` (public mainnet by
//! default). Simulations need a funded fee payer; with signature verification off,
//! any funded system account works, so the test borrows the wallet of a trader it
//! just watched trade (simulation only: nothing is signed or sent for it).

use apex_core::adapter::ChainAdapter;
use apex_core::order::{QuoteRequest, Side};
use apex_core::signal::SignalKind;
use apex_core::chain::Chain;
use apex_solana::config::Endpoint;
use apex_solana::consts::{SYSTEM_PROGRAM, TOKEN_2022_PROGRAM, USDC_MINT, WSOL_MINT};
use apex_solana::feed::FeedEvent;
use apex_solana::jupiter::QuoteOptions;
use apex_solana::{Pubkey, SolanaAdapter, SolanaConfig};
use std::str::FromStr;
use std::sync::Arc;
use std::time::{Duration, Instant};
use tokio::sync::mpsc;
use tokio_util::sync::CancellationToken;

fn config() -> SolanaConfig {
    let mut c = SolanaConfig::public_mainnet();
    if let Ok(u) = std::env::var("APEX_SOLANA_RPC") {
        c.rpc = vec![Endpoint { label: "env".into(), url: u }];
    }
    if let Ok(u) = std::env::var("APEX_SOLANA_WS") {
        c.ws = vec![Endpoint { label: "env".into(), url: u }];
    }
    c.hedge_after_ms = 1_500;
    c
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn live_mainnet_round_trip_feed_and_quotes() {
    if std::env::var("APEX_LIVE_SOLANA").is_err() {
        eprintln!("skipped (set APEX_LIVE_SOLANA=1)");
        return;
    }
    let cancel = CancellationToken::new();
    // 1. feed: wait for a standard (SOL-quoted, non-mayhem) launch, and a funded trader
    let mut scout_cfg = config();
    scout_cfg.feed.emit_trades = true;
    let scout = Arc::new(SolanaAdapter::new(scout_cfg, None).unwrap());
    let (tx, mut rx) = mpsc::channel(8192);
    let handles = scout.spawn_launch_feed(tx, cancel.clone());
    let started = Instant::now();
    let (mut launches, mut ticks) = (0, 0);
    let mut ages = Vec::new();
    let mut target = None;
    let mut payer: Option<Pubkey> = None;
    let mut checked = std::collections::HashSet::new();
    while started.elapsed() < Duration::from_secs(120) && (target.is_none() || payer.is_none() || launches < 5) {
        let Ok(Some(ev)) = tokio::time::timeout(Duration::from_secs(5), rx.recv()).await else { continue };
        match ev {
            FeedEvent::Signal(s) if s.kind == SignalKind::Launch => {
                launches += 1;
                ages.push(s.age_ms);
                let flags = &s.meta.as_ref().unwrap().flags;
                if target.is_none() && !flags.iter().any(|f| f == "mayhem" || f == "non_sol_quote") {
                    target = Some(s);
                }
            }
            FeedEvent::Trade(t) => {
                ticks += 1;
                if payer.is_none() && checked.len() < 40 && checked.insert(t.trader.clone()) {
                    let k = Pubkey::from_str(&t.trader).unwrap();
                    if let Ok((_, Some(a))) = scout.rpc().get_account(&k, "confirmed").await {
                        if a.owner == SYSTEM_PROGRAM && a.lamports > 200_000_000 && a.data.is_empty() {
                            payer = Some(k);
                        }
                    }
                }
            }
            _ => {}
        }
    }
    let launch = target.expect("a standard Pump.fun launch within 120 s");
    let payer = payer.expect("a funded trader within 120 s");
    ages.sort_unstable();
    println!(
        "LIVE feed: {launches} launches and {ticks} trade ticks in {:.1}s; launch signal age (ms since its slot was first seen) p50={} max={}",
        started.elapsed().as_secs_f64(),
        ages[ages.len() / 2],
        ages.last().unwrap()
    );
    // one adapter for feed and execution, as in production: the feed's curve cache
    // prices the launch with no RPC round trip
    let adapter = scout;
    adapter.set_simulation_payer(Some(payer));
    adapter.start(cancel.clone()).await.expect("adapter start (blockhash, Global, FeeConfig decoded live)");
    println!("LIVE start ok: Global + FeeConfig decoded from mainnet; simulation payer {payer}");
    let mint = Pubkey::from_str(&launch.token).unwrap();

    // 2. mint facts
    let info = adapter.mint_info(&mint).await.unwrap();
    println!(
        "LIVE mint {mint}: program={} decimals={} mint_authority={:?} freeze={:?} metadata_pointer={} risk_flags={:?}",
        if info.program == TOKEN_2022_PROGRAM { "token-2022" } else { "spl-token" },
        info.decimals,
        info.mint_authority,
        info.freeze_authority,
        info.extensions.metadata_pointer.is_some(),
        info.sell_risk_flags()
    );
    assert_eq!(info.decimals, 6, "Pump.fun mints have 6 decimals");

    // 3. local quote vs the program, then the round trip (the sell-side honeypot check)
    let lamports = 10_000_000u128; // 0.01 SOL
    let q = adapter.quote(&QuoteRequest { chain: Chain::Solana, side: Side::Buy, token: launch.token.clone(), amount_in: lamports, slippage_bps: 500, venue_hint: None }).await.unwrap();
    let rt = adapter.simulate_round_trip(&launch.token, lamports).await.expect("round trip simulates");
    println!(
        "LIVE round trip on {mint}: sell_ok={} quote_in={} tokens={} quote_back={} loss={}bps units={:?} | local quote tokens={} (route {:?})",
        rt.sell_ok, rt.quote_in, rt.tokens_bought, rt.quote_back, rt.round_trip_loss_bps, rt.units_consumed, q.amount_out, q.route
    );
    assert!(rt.sell_ok, "a standard curve must be sellable: {:?}", rt.error);
    assert!(rt.quote_in <= lamports && rt.quote_in > lamports * 99 / 100, "spent the budget: {}", rt.quote_in);
    // fees (2 x 1.25%) plus round-trip price impact on a fresh curve
    assert!((200..=600).contains(&rt.round_trip_loss_bps), "loss {} bps", rt.round_trip_loss_bps);
    let drift = (rt.tokens_bought as i128 - q.amount_out as i128).unsigned_abs();
    println!("LIVE quote drift vs simulation: {drift} base units ({:.4}%)", drift as f64 * 100.0 / q.amount_out.max(1) as f64);

    // 4. the real order path: prepare -> simulate -> (dry-run) broadcast -> status.
    // Paper mode with no wallet trades as the funded simulation identity, so the
    // paper fill is what the chain would actually have done.
    use apex_core::ids::{IdempotencyKey, OrderId};
    use apex_core::order::{ExecPolicy, OrderIntent, OrderStatus};
    let intent = OrderIntent {
        order_id: OrderId::derive("live-test", &IdempotencyKey::new(&launch.token), "entry"),
        chain: Chain::Solana,
        side: Side::Buy,
        token: launch.token.clone(),
        amount_in: lamports,
        min_out: None,
        max_slippage_bps: 1_500,
        venue_hint: None,
        policy: ExecPolicy::default(),
        strategy: "live-test".into(),
        cause: launch.idempotency_key(),
    };
    let t = Instant::now();
    let prepared = adapter.prepare(&intent).await.expect("prepare");
    let prep_us = t.elapsed().as_micros();
    let tx: solana_transaction::versioned::VersionedTransaction = wincode::deserialize(&prepared.wire[0]).unwrap();
    let solana_message::VersionedMessage::V0(msg) = &tx.message else { panic!("v0 message") };
    println!(
        "LIVE prepare: {} bytes, {} instructions, fee estimate {} lamports, built+signed in {prep_us} us (curve cached, no RPC)",
        prepared.wire[0].len(),
        msg.instructions.len(),
        prepared.fee_estimate
    );
    assert_eq!(msg.instructions.len(), 4, "cu limit, cu price, ata, buy");
    let sim = adapter.simulate(&prepared).await.unwrap();
    println!("LIVE simulate(prepared): success={} units={:?} error={:?}", sim.success, sim.units_consumed, sim.error);
    assert!(sim.success, "the prepared buy executes: {:?} {:?}", sim.error, sim.logs.iter().rev().take(4).collect::<Vec<_>>());
    let receipt = adapter.broadcast(&prepared).await.unwrap();
    assert_eq!(receipt.paths[0].path, "dry_run");
    let status = adapter.status(&receipt).await.unwrap();
    println!("LIVE dry-run broadcast -> status {status:?}");
    assert!(matches!(status, OrderStatus::Landed { success: true, .. }), "paper fill: {status:?}");

    // 5. aggregator route
    let jup = apex_solana::jupiter::JupiterClient::new(Default::default()).unwrap();
    let jq = jup.quote(&WSOL_MINT, &USDC_MINT, 100_000_000, 50, &QuoteOptions::default()).await.unwrap();
    println!("LIVE jupiter: 0.1 SOL -> {} USDC base units via {:?}", jq.out_amount, jq.labels);
    assert!(jq.out_amount > 0);

    // 6. holdings parse on a real wallet
    let h = adapter.holdings(&payer.to_string()).await.unwrap();
    println!("LIVE holdings of {payer}: {} lamports, {} token accounts", h.native, h.tokens.len());

    cancel.cancel();
    for h in handles {
        let _ = tokio::time::timeout(Duration::from_secs(5), h).await;
    }
}
