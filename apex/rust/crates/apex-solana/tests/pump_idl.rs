//! Conformance with the on-chain Anchor IDLs (`idl/*.json`, fetched 2026-12-06).
//!
//! Re-fetch with `scripts/solana/onchain_probe.py fetch-idls`; if Pump.fun changes an
//! instruction, event or account the adapter relies on, these tests fail and say
//! where. PDAs are derived from the IDL's own seed definitions, so the test does not
//! inherit any assumption from the builders it checks.

use apex_solana::consts::{ATA_PROGRAM, PUMP_PROGRAM, TOKEN_2022_PROGRAM};
use apex_solana::pumpfun::{self, disc, ix};
use apex_solana::Pubkey;
use serde_json::Value;
use solana_keypair::Keypair;
use solana_signer::Signer;
use std::collections::HashMap;
use std::str::FromStr;

fn idl(name: &str) -> Value {
    let p = format!("{}/idl/{name}.json", env!("CARGO_MANIFEST_DIR"));
    serde_json::from_str(&std::fs::read_to_string(p).unwrap()).unwrap()
}

fn find<'a>(arr: &'a Value, name: &str) -> &'a Value {
    arr.as_array().unwrap().iter().find(|x| x["name"] == name).unwrap_or_else(|| panic!("{name} not in IDL"))
}

fn disc_of(v: &Value) -> [u8; 8] {
    let b: Vec<u8> = v["discriminator"].as_array().unwrap().iter().map(|x| x.as_u64().unwrap() as u8).collect();
    b.try_into().unwrap()
}

/// Resolve an IDL PDA spec against known account values.
fn resolve_pda(spec: &Value, known: &HashMap<String, Pubkey>) -> Option<Pubkey> {
    let mut seeds: Vec<Vec<u8>> = Vec::new();
    for s in spec["seeds"].as_array()? {
        match s["kind"].as_str()? {
            "const" => seeds.push(s["value"].as_array()?.iter().map(|x| x.as_u64().unwrap() as u8).collect()),
            "account" => seeds.push(known.get(s["path"].as_str()?)?.to_bytes().to_vec()),
            _ => return None,
        }
    }
    let program = match spec.get("program") {
        None => PUMP_PROGRAM,
        Some(p) if p["kind"] == "const" => {
            let b: Vec<u8> = p["value"].as_array()?.iter().map(|x| x.as_u64().unwrap() as u8).collect();
            Pubkey::new_from_array(b.try_into().ok()?)
        }
        Some(p) => *known.get(p["path"].as_str()?)?,
    };
    let refs: Vec<&[u8]> = seeds.iter().map(Vec::as_slice).collect();
    Some(Pubkey::find_program_address(&refs, &program).0)
}

fn check_instruction(name: &str, built: &solana_instruction::Instruction, known: &HashMap<String, Pubkey>, args_len: usize) {
    let pump = idl("pump");
    let spec = find(&pump["instructions"], name);
    assert_eq!(built.data[..8], disc_of(spec), "{name}: discriminator");
    assert_eq!(built.data.len(), args_len, "{name}: argument bytes");
    let accounts = spec["accounts"].as_array().unwrap();
    // the IDL's accounts, then exactly the two remaining accounts the deployed program needs
    assert_eq!(built.accounts.len(), accounts.len() + 2, "{name}: account count");
    let extra = &built.accounts[accounts.len()..];
    let mint = known["mint"];
    assert_eq!(extra[0].pubkey, Pubkey::find_program_address(&[b"bonding-curve-v2", mint.as_array()], &PUMP_PROGRAM).0, "{name}: bonding-curve-v2");
    assert!(!extra[0].is_writable && !extra[0].is_signer);
    assert_eq!(extra[1].pubkey, known["buyback_fee_recipient"], "{name}: buyback recipient");
    assert!(extra[1].is_writable && !extra[1].is_signer);
    for (i, (meta, a)) in built.accounts.iter().zip(accounts).enumerate() {
        let an = a["name"].as_str().unwrap();
        assert_eq!(meta.is_writable, a["writable"].as_bool().unwrap_or(false), "{name}[{i}] {an}: writable");
        assert_eq!(meta.is_signer, a["signer"].as_bool().unwrap_or(false), "{name}[{i}] {an}: signer");
        if let Some(addr) = a.get("address").and_then(Value::as_str) {
            assert_eq!(meta.pubkey, Pubkey::from_str(addr).unwrap(), "{name}[{i}] {an}: fixed address");
        } else if let Some(pda) = a.get("pda") {
            let want = resolve_pda(pda, known).unwrap_or_else(|| panic!("{name}[{i}] {an}: unresolvable PDA"));
            assert_eq!(meta.pubkey, want, "{name}[{i}] {an}: PDA");
        } else if let Some(k) = known.get(an) {
            assert_eq!(meta.pubkey, *k, "{name}[{i}] {an}");
        }
    }
}

#[test]
fn trade_instructions_match_the_idl() {
    let mint = Keypair::new().pubkey();
    let user = Keypair::new().pubkey();
    let creator = Keypair::new().pubkey();
    let fee_recipient = Keypair::new().pubkey();
    let buyback = Keypair::new().pubkey();
    let bonding_curve = pumpfun::bonding_curve(&mint);
    let acc = ix::TradeAccounts::derive(mint, bonding_curve, creator, TOKEN_2022_PROGRAM, user, fee_recipient, buyback);
    let mut known: HashMap<String, Pubkey> = HashMap::new();
    known.insert("mint".into(), mint);
    known.insert("user".into(), user);
    known.insert("bonding_curve".into(), bonding_curve);
    known.insert("bonding_curve.creator".into(), creator);
    known.insert("token_program".into(), TOKEN_2022_PROGRAM);
    known.insert("fee_recipient".into(), fee_recipient);
    known.insert("associated_user".into(), pumpfun::ata(&user, &mint, &TOKEN_2022_PROGRAM));
    known.insert("fee_program".into(), apex_solana::consts::PUMP_FEE_PROGRAM);
    known.insert("buyback_fee_recipient".into(), buyback);
    check_instruction("buy", &ix::buy(&acc, 1, 2, false), &known, 25);
    check_instruction("buy_exact_sol_in", &ix::buy_exact_sol_in(&acc, 1, 2, true), &known, 25);
    check_instruction("sell", &ix::sell(&acc, 1, 2), &known, 24);
    // the user's token account is a standard ATA (not declared as a PDA in the IDL)
    assert_eq!(acc.user_ata, Pubkey::find_program_address(&[user.as_array(), TOKEN_2022_PROGRAM.as_array(), mint.as_array()], &ATA_PROGRAM).0);
}

fn field_names(idl: &Value, ty: &str) -> Vec<String> {
    find(&idl["types"], ty)["type"]["fields"].as_array().unwrap().iter().map(|f| f["name"].as_str().unwrap().to_owned()).collect()
}

#[test]
fn decoded_layouts_match_the_idl_field_order() {
    let pump = idl("pump");
    // the order in which the decoders read fields (pumpfun/{events,accounts}.rs)
    let expect: &[(&str, &[&str])] = &[
        ("CreateEvent", &["name", "symbol", "uri", "mint", "bonding_curve", "user", "creator", "timestamp", "virtual_token_reserves", "virtual_sol_reserves", "real_token_reserves", "token_total_supply", "token_program", "is_mayhem_mode", "is_cashback_enabled", "quote_mint", "virtual_quote_reserves", "creator_fee_bps", "is_holder_reward"]),
        ("TradeEvent", &["mint", "sol_amount", "token_amount", "is_buy", "user", "timestamp", "virtual_sol_reserves", "virtual_token_reserves", "real_sol_reserves", "real_token_reserves", "fee_recipient", "fee_basis_points", "fee", "creator", "creator_fee_basis_points", "creator_fee", "track_volume", "total_unclaimed_tokens", "total_claimed_tokens", "current_sol_volume", "last_update_timestamp", "ix_name", "mayhem_mode", "cashback_fee_basis_points", "cashback", "buyback_fee_basis_points", "buyback_fee", "shareholders", "quote_mint", "quote_amount", "virtual_quote_reserves", "real_quote_reserves", "holder_rewards_bps", "holder_rewards"]),
        ("CompleteEvent", &["user", "mint", "bonding_curve", "timestamp", "quote_mint"]),
        ("CompletePumpAmmMigrationEvent", &["user", "mint", "mint_amount", "sol_amount", "pool_migration_fee", "bonding_curve", "timestamp", "pool", "quote_mint"]),
        ("BondingCurve", &["virtual_token_reserves", "virtual_quote_reserves", "real_token_reserves", "real_quote_reserves", "token_total_supply", "complete", "creator", "is_mayhem_mode", "is_cashback_coin", "quote_mint", "creator_fee_bps", "can_edit_creator_fee", "is_holder_reward"]),
        ("FeeConfig", &["bump", "admin", "flat_fees", "fee_tiers", "stable_fee_tiers", "exotic_flat_fees"]),
    ];
    for (ty, fields) in expect {
        assert_eq!(field_names(&pump, ty), *fields, "{ty}: the IDL changed; update the decoder");
    }
    let global = field_names(&pump, "Global");
    assert_eq!(global.len(), 29, "Global field count");
    assert_eq!(global.last().unwrap(), "is_holder_reward_enabled");
    for (ev, d) in [("CreateEvent", disc::EV_CREATE), ("TradeEvent", disc::EV_TRADE), ("CompleteEvent", disc::EV_COMPLETE), ("CompletePumpAmmMigrationEvent", disc::EV_COMPLETE_AMM_MIGRATION)] {
        assert_eq!(disc_of(find(&pump["events"], ev)), d, "{ev} discriminator");
    }
    for (acct, d) in [("BondingCurve", disc::ACC_BONDING_CURVE), ("Global", disc::ACC_GLOBAL), ("FeeConfig", disc::ACC_FEE_CONFIG)] {
        assert_eq!(disc_of(find(&pump["accounts"], acct)), d, "{acct} discriminator");
    }
    let amm = idl("pump_amm");
    assert_eq!(disc_of(find(&amm["events"], "CreatePoolEvent")), apex_solana::launches::PUMPSWAP_CREATE_POOL);
    assert_eq!(field_names(&amm, "CreatePoolEvent").last().unwrap(), "is_mayhem_mode");
    assert_eq!(field_names(&amm, "CreatePoolEvent").len(), 21);
}
