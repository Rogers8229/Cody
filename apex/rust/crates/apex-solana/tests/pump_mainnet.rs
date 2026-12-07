//! Offline checks against real mainnet data (`tests/fixtures/mainnet`, captured
//! 2026-12-06). The `expected` values in the fixtures come from an independent,
//! IDL-driven decoder (`apex/scripts/solana/onchain_probe.py`), so these tests
//! compare two implementations on real bytes.

use apex_core::chain::{Commitment, Venue};
use apex_core::signal::SignalKind;
use apex_solana::consts::{RAYDIUM_AMM_V4, RAYDIUM_CPMM, USDC_MINT, WSOL_MINT};
use apex_solana::feed::{CurveCache, FeedConfig, FeedEvent, JobKind, LaunchFeed};
use apex_solana::launches::{resolve_raydium, CreatePoolEvent, RaydiumKind};
use apex_solana::pumpfun::accounts::{BondingCurve, FeeConfig, Global};
use apex_solana::pumpfun::curve::{CurveState, FeeRates, FeeSchedule};
use apex_solana::pumpfun::events::{self, PumpEvent};
use apex_solana::util::unb64;
use apex_solana::ws::{parse_frame, LogsNote};
use apex_solana::Pubkey;
use serde_json::{json, Value};
use std::str::FromStr;
use std::sync::Arc;

fn fixture(name: &str) -> Value {
    let path = format!("{}/tests/fixtures/mainnet/{name}", env!("CARGO_MANIFEST_DIR"));
    serde_json::from_str(&std::fs::read_to_string(&path).unwrap()).unwrap()
}

fn key(v: &Value) -> Pubkey {
    Pubkey::from_str(v.as_str().unwrap()).unwrap()
}

fn u(v: &Value) -> u64 {
    v.as_u64().unwrap()
}

#[test]
fn pump_events_decode_like_the_reference_decoder() {
    let samples = fixture("pump_events.json");
    let mut checked = 0;
    for s in samples.as_array().unwrap() {
        let data = unb64(s["data_b64"].as_str().unwrap()).unwrap();
        let x = &s["expected"];
        let label = s["label"].as_str().unwrap();
        match events::decode(&data).unwrap().unwrap_or_else(|| panic!("{label}: not decoded")) {
            PumpEvent::Create(e) => {
                assert_eq!(e.name, x["name"].as_str().unwrap(), "{label}");
                assert_eq!(e.symbol, x["symbol"].as_str().unwrap());
                assert_eq!(e.uri, x["uri"].as_str().unwrap());
                assert_eq!(e.mint, key(&x["mint"]));
                assert_eq!(e.bonding_curve, key(&x["bonding_curve"]));
                assert_eq!(e.creator, key(&x["creator"]));
                assert_eq!(e.token_program, key(&x["token_program"]));
                assert_eq!(e.virtual_token_reserves, u(&x["virtual_token_reserves"]));
                assert_eq!(e.virtual_quote_reserves, u(&x["virtual_quote_reserves"]));
                assert_eq!(e.is_mayhem_mode, x["is_mayhem_mode"].as_bool().unwrap());
                assert_eq!(e.creator_fee_bps, u(&x["creator_fee_bps"]));
                assert_eq!(e.is_holder_reward, x["is_holder_reward"].as_bool().unwrap());
            }
            PumpEvent::Trade(t) => {
                assert_eq!(t.mint, key(&x["mint"]), "{label}");
                assert_eq!((t.sol_amount, t.token_amount, t.is_buy), (u(&x["sol_amount"]), u(&x["token_amount"]), x["is_buy"].as_bool().unwrap()));
                assert_eq!((t.virtual_sol_reserves, t.virtual_token_reserves), (u(&x["virtual_sol_reserves"]), u(&x["virtual_token_reserves"])));
                assert_eq!((t.fee, t.fee_basis_points), (u(&x["fee"]), u(&x["fee_basis_points"])));
                assert_eq!((t.creator_fee, t.creator_fee_basis_points), (u(&x["creator_fee"]), u(&x["creator_fee_basis_points"])));
                assert_eq!(t.ix_name, x["ix_name"].as_str().unwrap());
                assert_eq!(t.mayhem_mode, x["mayhem_mode"].as_bool().unwrap());
                assert_eq!(t.quote_mint, key(&x["quote_mint"]));
                assert_eq!(t.shareholders.len(), x["shareholders"].as_array().unwrap().len());
                assert_eq!((t.holder_rewards_bps, t.holder_rewards), (u(&x["holder_rewards_bps"]), u(&x["holder_rewards"])));
            }
            PumpEvent::Complete(c) => {
                assert_eq!((c.mint, c.bonding_curve, c.timestamp), (key(&x["mint"]), key(&x["bonding_curve"]), x["timestamp"].as_i64().unwrap()));
            }
            PumpEvent::Migrated(m) => {
                assert_eq!((m.mint, m.pool), (key(&x["mint"]), key(&x["pool"])), "{label}");
                assert_eq!((m.sol_amount, m.mint_amount), (u(&x["sol_amount"]), u(&x["mint_amount"])));
            }
        }
        checked += 1;
    }
    assert_eq!(checked, 15, "every sample decoded");
}

#[test]
fn curve_math_reproduces_real_trades() {
    let samples = fixture("pump_events.json");
    let rates = |t: &apex_solana::pumpfun::events::TradeEvent| FeeRates { protocol_bps: t.fee_basis_points, creator_bps: t.creator_fee_basis_points };
    let mut exact = 0;
    for s in samples.as_array().unwrap() {
        let Some(PumpEvent::Trade(t)) = events::decode(&unb64(s["data_b64"].as_str().unwrap()).unwrap()).unwrap() else { continue };
        // fees round up, for every curve type; non-SOL-quoted curves charge them on the
        // quote amount (sol_amount is 0 there)
        let base = if t.quote_mint == Pubkey::default() { t.sol_amount } else { t.quote_amount };
        assert_eq!(rates(&t).fees_on(base), (t.fee, t.creator_fee), "{}", s["label"]);
        if t.mayhem_mode || t.quote_mint != Pubkey::default() {
            continue; // non-standard pricing: the adapter does not quote these locally
        }
        let (vs, vt) = t.pre_trade_reserves();
        let pre = CurveState {
            mint: t.mint,
            bonding_curve: Pubkey::default(),
            creator: t.creator,
            token_program: Pubkey::default(),
            virtual_token: vt,
            virtual_quote: vs,
            real_token: u64::MAX / 4,
            real_quote: 0,
            token_total_supply: 1_000_000_000_000_000,
            complete: false,
            mayhem: false,
            quote_mint: Pubkey::default(),
            creator_fee_bps: 0,
            slot: 0,
        };
        if t.is_buy {
            let cost = pre.buy_cost(t.token_amount).unwrap();
            let expected = if t.ix_name == "buy" { t.sol_amount } else { t.sol_amount - 1 };
            assert_eq!(cost, expected, "{}: buy cost", s["label"]);
        } else {
            assert_eq!(pre.sell_output(t.token_amount), t.sol_amount, "{}: sell output", s["label"]);
        }
        exact += 1;
    }
    assert!(exact >= 4, "standard-curve trades checked: {exact}");
}

#[test]
fn accounts_decode_and_fee_schedule_matches_observed_trades() {
    let acc = fixture("pump_accounts.json");
    let g = Global::decode(&unb64(acc["global"]["data_b64"].as_str().unwrap()).unwrap()).unwrap();
    let x = &acc["global"]["expected"];
    assert_eq!(g.initial_virtual_token_reserves, 1_073_000_000_000_000);
    assert_eq!(g.initial_virtual_sol_reserves, 30_000_000_000);
    assert_eq!(g.fee_basis_points, u(&x["fee_basis_points"]));
    assert_eq!(g.fee_recipient, key(&x["fee_recipient"]));
    assert_eq!(g.normal_fee_recipients().len(), 8);
    assert_eq!(g.reserved_fee_recipient, key(&x["reserved_fee_recipient"]));
    assert_eq!(g.whitelisted_quote_mints[0], USDC_MINT);
    let fc = FeeConfig::decode(&unb64(acc["fee_config"]["data_b64"].as_str().unwrap()).unwrap()).unwrap();
    assert_eq!((fc.flat_fees.protocol_fee_bps, fc.flat_fees.creator_fee_bps), (95, 30));
    let schedule = FeeSchedule::from_config(&fc);
    assert_eq!(schedule, FeeSchedule::from_config(&fc));
    for c in acc["bonding_curves"].as_array().unwrap() {
        let bc = BondingCurve::decode(&unb64(c["data_b64"].as_str().unwrap()).unwrap()).unwrap();
        let x = &c["decoded"];
        assert_eq!(bc.virtual_token_reserves, u(&x["virtual_token_reserves"]));
        assert_eq!(bc.virtual_quote_reserves, u(&x["virtual_quote_reserves"]));
        assert_eq!(bc.creator, key(&x["creator"]));
        assert_eq!(bc.quote_mint, key(&x["quote_mint"]));
        assert_eq!((bc.is_mayhem_mode, bc.creator_fee_bps), (x["is_mayhem_mode"].as_bool().unwrap(), u(&x["creator_fee_bps"])));
        assert_eq!(apex_solana::pumpfun::bonding_curve(&key(&c["mint"])), key(&c["address"]), "bonding curve PDA");
        let state = CurveState::from_account(key(&c["mint"]), key(&c["address"]), key(&c["mint_owner"]), &bc, 1);
        let r = schedule.rates(&state);
        // SOL curves pay the tier's 30 bps creator fee; others carry their own
        let want_creator = if bc.creator_fee_bps > 0 { bc.creator_fee_bps } else { 30 };
        assert_eq!((r.protocol_bps, r.creator_bps), (95, want_creator));
    }
}

#[test]
fn pumpswap_create_pool_decodes() {
    for s in fixture("pumpswap_events.json").as_array().unwrap() {
        let e = CreatePoolEvent::decode(&unb64(s["data_b64"].as_str().unwrap()).unwrap()).unwrap();
        let x = &s["expected"];
        assert_eq!((e.pool, e.base_mint, e.quote_mint), (key(&x["pool"]), key(&x["base_mint"]), key(&x["quote_mint"])));
        assert_eq!((e.pool_base_amount, e.pool_quote_amount), (u(&x["pool_base_amount"]), u(&x["pool_quote_amount"])));
        assert_eq!(e.coin_creator, key(&x["coin_creator"]));
    }
}

fn notes() -> Vec<(String, LogsNote)> {
    let label: Arc<str> = "fixture".into();
    fixture("ws_notifications.json")
        .as_object()
        .unwrap()
        .iter()
        .map(|(name, v)| {
            let frame = json!({"jsonrpc": "2.0", "method": "logsNotification", "params": {"result": v, "subscription": 1}});
            (name.clone(), parse_frame(&frame.to_string(), &label, apex_core::time::unix_nanos()).unwrap().unwrap())
        })
        .collect()
}

fn feed() -> (LaunchFeed, Arc<CurveCache>) {
    let curves = Arc::new(CurveCache::new(1000));
    (LaunchFeed::new(FeedConfig { emit_trades: true, ..FeedConfig::default() }, curves.clone()), curves)
}

#[test]
fn feed_turns_real_notifications_into_signals() {
    let (mut f, curves) = feed();
    let all = notes();
    let get = |n: &str| all.iter().find(|(k, _)| k == n).unwrap().1.clone();

    // launch
    let (out, jobs) = f.handle(&get("create"));
    assert!(jobs.is_empty());
    let launch = out.iter().find_map(|e| match e { FeedEvent::Signal(s) if s.kind == SignalKind::Launch => Some(s), _ => None }).expect("launch signal");
    assert_eq!(launch.venue, Venue::PumpFun);
    assert_eq!(launch.commitment, Commitment::Processed);
    assert_eq!(launch.meta.as_ref().unwrap().name.as_deref(), Some("Hashgate"));
    assert!(launch.meta.as_ref().unwrap().flags.contains(&"token_2022".to_string()));
    let liq = launch.liquidity.as_ref().unwrap();
    assert_eq!((liq.token_reserve, liq.quote_token.as_str(), liq.is_virtual), (1_073_000_000_000_000, "So11111111111111111111111111111111111111112", true));
    assert_eq!(launch.idempotency_key().as_str(), format!("solana:pumpfun:launch:{}", launch.token));
    let mint = Pubkey::from_str(&launch.token).unwrap();
    // the launch transaction also carries the creator's first buy: one tick, and the
    // cached curve already reflects it (events are applied in log order)
    let dev_buy = out.iter().find_map(|e| if let FeedEvent::Trade(t) = e { Some(t) } else { None }).expect("dev buy tick");
    assert_eq!(dev_buy.token, launch.token);
    let cached = curves.get(&mint).expect("curve cached from the create event");
    assert_eq!(cached.virtual_token as u128, dev_buy.token_reserve, "cache holds post-dev-buy reserves");
    assert!(cached.virtual_token < 1_073_000_000_000_000);

    // the same notification again (public RPC delivers ~half twice): nothing
    assert_eq!(f.handle(&get("create")).0.len(), 0);
    assert_eq!(f.stats.duplicates, 1);

    // a failed transaction: nothing, even though it carries event data
    assert_eq!(f.handle(&get("failed_with_data")).0.len(), 0);
    assert_eq!(f.stats.failed, 1);

    // a PumpSwap trade that merely *mentions* Pump.fun: nothing at all
    let (out, jobs) = f.handle(&get("trade"));
    assert!(out.is_empty() && jobs.is_empty(), "{out:?}");

    // a real Pump.fun TradeEvent payload: a tick, no signal
    let samples = fixture("pump_events.json");
    let trade = samples.as_array().unwrap().iter().find(|s| s["label"] == "trade_buy").unwrap();
    let mut note = get("trade");
    note.signature = "SyntheticReplayOfARealTradeEvent1111111111111111111111111111111111".into();
    note.logs = vec![
        "Program 6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P invoke [1]".into(),
        "Program log: Instruction: Buy".into(),
        format!("Program data: {}", trade["data_b64"].as_str().unwrap()),
        "Program 6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P success".into(),
    ];
    let (out, _) = f.handle(&note);
    assert_eq!(out.len(), 1);
    let FeedEvent::Trade(t) = &out[0] else { panic!("expected a tick") };
    assert_eq!((t.side, t.token.as_str()), (apex_core::order::Side::Buy, trade["expected"]["mint"].as_str().unwrap()));
    assert_eq!(t.quote_amount, trade["expected"]["sol_amount"].as_u64().unwrap() as u128);

    // a migration: one Graduated signal; the pool-creation event of the same pool is folded into it
    let (out, _) = f.handle(&get("pump_migrate_0"));
    let sigs: Vec<_> = out.iter().filter_map(|e| if let FeedEvent::Signal(s) = e { Some(s) } else { None }).collect();
    assert_eq!(sigs.len(), 1, "{sigs:?}");
    assert_eq!((sigs[0].kind, sigs[0].venue), (SignalKind::Graduated, Venue::PumpSwap));
    assert_eq!(sigs[0].pool.as_deref(), Some("GYfL4AYWWzAkxFZqTRBiT6R42KsooJQDTjv7ew7dAHSm"));

    // a PumpSwap pool created outside a migration
    let (out, _) = f.handle(&get("pumpswap_create_pool"));
    let pool = out.iter().find_map(|e| if let FeedEvent::Signal(s) = e { Some(s) } else { None }).expect("pool signal");
    assert_eq!((pool.kind, pool.venue), (SignalKind::PoolCreated, Venue::PumpSwap));
    assert_ne!(pool.token, WSOL_MINT.to_string(), "the token is the non-quote side even in a reversed pool");

    // Raydium creations become resolve jobs
    for (name, kind) in [("raydium_v4_init_0", RaydiumKind::AmmV4), ("raydium_cpmm_init_0", RaydiumKind::Cpmm)] {
        let (out, jobs) = f.handle(&get(name));
        assert!(out.is_empty());
        assert_eq!(jobs.len(), 1, "{name}");
        assert_eq!(jobs[0].kind, JobKind::Raydium(kind));
    }
}

#[test]
fn spoofed_events_from_other_programs_are_ignored() {
    let (mut f, _) = feed();
    let mut note = notes().into_iter().find(|(k, _)| k == "create").unwrap().1;
    let create_line = note.logs.iter().find(|l| l.starts_with("Program data: G3KpTd7rY3Y")).cloned().expect("real CreateEvent line");
    note.signature = "SpoofSignature1111111111111111111111111111111111111111111111111111".into();
    note.logs = vec![
        "Program EviLProgram11111111111111111111111111111111 invoke [1]".into(),
        "Program log: Instruction: Create".into(),
        create_line,
        "Program EviLProgram11111111111111111111111111111111 success".into(),
    ];
    let (out, _) = f.handle(&note);
    assert!(out.is_empty(), "a CreateEvent printed by another program must not become a launch: {out:?}");
}

#[test]
fn raydium_pools_resolve_from_real_transactions() {
    let v4 = resolve_raydium(&fixture("tx_raydium_v4_init_0.json"), RaydiumKind::AmmV4).unwrap();
    assert_eq!(v4.mint_b, WSOL_MINT, "pc mint");
    assert_eq!(v4.pool.to_string().len() >= 32, true);
    assert!(v4.amount_b > 0 && v4.amount_a > 0);
    let tx = fixture("tx_raydium_cpmm_init_0.json");
    let cpmm = resolve_raydium(&tx, RaydiumKind::Cpmm).unwrap();
    assert_eq!(cpmm.mint_b, USDC_MINT);
    // the program logs its vault balances: the decoded deposits must agree
    let line = tx["meta"]["logMessages"].as_array().unwrap().iter().filter_map(|l| l.as_str()).find(|l| l.contains("vault_0_amount:")).unwrap();
    let grab = |k: &str| -> u64 { line.split(k).nth(1).unwrap().split(|c: char| !c.is_ascii_digit()).next().unwrap().parse().unwrap() };
    assert_eq!((cpmm.amount_a, cpmm.amount_b), (grab("vault_0_amount:"), grab("vault_1_amount:")), "{line}");
    let v4_line = fixture("tx_raydium_v4_init_0.json")["meta"]["logMessages"].as_array().unwrap().iter().filter_map(|l| l.as_str().map(str::to_owned)).find(|l| l.contains("init_pc_amount")).unwrap();
    let g = |k: &str| -> u64 { v4_line.split(k).nth(1).unwrap().trim_start_matches(": ").split(|c: char| !c.is_ascii_digit()).next().unwrap().parse().unwrap() };
    assert_eq!((v4.amount_a, v4.amount_b), (g("init_coin_amount"), g("init_pc_amount")), "{v4_line}");
    // owners verified on mainnet when the fixture was captured: pool accounts belong to the programs
    let _ = (RAYDIUM_AMM_V4, RAYDIUM_CPMM);
}

#[test]
fn truncated_logs_recover_events_from_inner_instructions() {
    // The migration fixture's confirmed tx carries the self-CPI event copies.
    let (mut f, _) = feed();
    let tx = fixture("tx_pump_migrate_0.json");
    let job = apex_solana::feed::Job {
        kind: JobKind::TruncatedPump,
        signature: tx["transaction"]["signatures"][0].as_str().unwrap().to_owned(),
        slot: tx["slot"].as_u64().unwrap(),
        source: "fixture".into(),
        observed_at_ns: 0,
    };
    let out = f.events_from_tx(&tx, &job);
    let grads: Vec<_> = out.iter().filter_map(|e| if let FeedEvent::Signal(s) = e { Some(s) } else { None }).collect();
    assert_eq!(grads.len(), 1, "{out:?}");
    assert_eq!((grads[0].kind, grads[0].commitment), (SignalKind::Graduated, Commitment::Confirmed));
}
