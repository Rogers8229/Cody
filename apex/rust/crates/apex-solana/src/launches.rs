//! Launch and pool-creation decoding for PumpSwap and Raydium.
//!
//! * PumpSwap `CreatePoolEvent` arrives in the logs (finding #10), so it is decoded
//!   straight from `logsSubscribe`.
//! * Raydium AMM v4 `initialize2` and CPMM `initialize` do not log the pool's mints
//!   (finding #13): the log only tells us *that* a pool was created. The resolver
//!   fetches the transaction and reads the accounts at the positions verified on
//!   mainnet: v4 amm=4, lp=7, coin=8, pc=9, market=16; CPMM pool=3, mint0=4,
//!   mint1=5, lp=6.

use crate::borsh::{BorshError, Reader};
use crate::consts::{RAYDIUM_AMM_V4, RAYDIUM_AMM_V4_STR, RAYDIUM_CPMM, RAYDIUM_CPMM_STR};
use crate::logs::LogItem;
use serde_json::Value;
use solana_address::Address as Pubkey;
use std::str::FromStr;

pub const PUMPSWAP_CREATE_POOL: [u8; 8] = [0xb1, 0x31, 0x0c, 0xd2, 0xa0, 0x76, 0xa7, 0x74];
/// Raydium CPMM `initialize` instruction discriminator.
pub const CPMM_INITIALIZE: [u8; 8] = [0xaf, 0xaf, 0x6d, 0x1f, 0x0d, 0x98, 0x9b, 0xed];
/// Raydium AMM v4 instruction tag for `initialize2`.
pub const AMM_V4_INITIALIZE2: u8 = 1;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CreatePoolEvent {
    pub timestamp: i64,
    pub index: u16,
    pub creator: Pubkey,
    pub base_mint: Pubkey,
    pub quote_mint: Pubkey,
    pub base_mint_decimals: u8,
    pub quote_mint_decimals: u8,
    pub base_amount_in: u64,
    pub quote_amount_in: u64,
    pub pool_base_amount: u64,
    pub pool_quote_amount: u64,
    pub minimum_liquidity: u64,
    pub initial_liquidity: u64,
    pub lp_token_amount_out: u64,
    pub pool_bump: u8,
    pub pool: Pubkey,
    pub lp_mint: Pubkey,
    pub user_base_token_account: Pubkey,
    pub user_quote_token_account: Pubkey,
    pub coin_creator: Pubkey,
    pub is_mayhem_mode: bool,
}

impl CreatePoolEvent {
    pub fn decode(data: &[u8]) -> Result<Self, BorshError> {
        let mut r = Reader::with_discriminator(data, &PUMPSWAP_CREATE_POOL)?;
        Ok(Self {
            timestamp: r.i64()?,
            index: r.u16()?,
            creator: r.pubkey()?,
            base_mint: r.pubkey()?,
            quote_mint: r.pubkey()?,
            base_mint_decimals: r.u8()?,
            quote_mint_decimals: r.u8()?,
            base_amount_in: r.u64()?,
            quote_amount_in: r.u64()?,
            pool_base_amount: r.u64()?,
            pool_quote_amount: r.u64()?,
            minimum_liquidity: r.u64()?,
            initial_liquidity: r.u64()?,
            lp_token_amount_out: r.u64()?,
            pool_bump: r.u8()?,
            pool: r.pubkey()?,
            lp_mint: r.pubkey()?,
            user_base_token_account: r.pubkey()?,
            user_quote_token_account: r.pubkey()?,
            coin_creator: r.pubkey()?,
            is_mayhem_mode: r.bool()?,
        })
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum RaydiumKind {
    AmmV4,
    Cpmm,
}

/// Does this attributed log item announce a Raydium pool creation?
pub fn raydium_init(item: &LogItem<'_>) -> Option<RaydiumKind> {
    let LogItem::Log { program: Some(p), text, .. } = item else { return None };
    if *p == RAYDIUM_AMM_V4_STR && text.starts_with("initialize2: InitializeInstruction2") {
        return Some(RaydiumKind::AmmV4);
    }
    if *p == RAYDIUM_CPMM_STR && *text == "Instruction: Initialize" {
        return Some(RaydiumKind::Cpmm);
    }
    None
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RaydiumPool {
    pub kind: RaydiumKind,
    pub pool: Pubkey,
    pub mint_a: Pubkey,
    pub mint_b: Pubkey,
    pub lp_mint: Pubkey,
    /// Initial deposits in base units, in the same order as the mints.
    pub amount_a: u64,
    pub amount_b: u64,
    pub creator: Pubkey,
    pub slot: u64,
    pub block_time: Option<i64>,
}

#[derive(Debug, thiserror::Error, PartialEq, Eq)]
pub enum ResolveError {
    #[error("transaction json missing {0}")]
    Missing(&'static str),
    #[error("no {0:?} pool-creation instruction in the transaction")]
    NotFound(RaydiumKind),
    #[error("account index {0} out of range")]
    Index(usize),
    #[error("instruction data too short")]
    Data,
}

/// All account keys of a `getTransaction` (encoding `json`) result: static keys, then
/// loaded writable, then loaded readonly, which is how instruction indices address them.
pub fn account_keys(tx: &Value) -> Result<Vec<Pubkey>, ResolveError> {
    let msg = tx.pointer("/transaction/message").ok_or(ResolveError::Missing("transaction.message"))?;
    let mut keys = Vec::new();
    let static_keys = msg.get("accountKeys").and_then(Value::as_array).ok_or(ResolveError::Missing("accountKeys"))?;
    for k in static_keys {
        // jsonParsed encodes keys as objects; json encodes them as strings
        let s = k.as_str().or_else(|| k.get("pubkey").and_then(Value::as_str)).ok_or(ResolveError::Missing("key"))?;
        keys.push(Pubkey::from_str(s).map_err(|_| ResolveError::Missing("valid key"))?);
    }
    for part in ["writable", "readonly"] {
        if let Some(arr) = tx.pointer(&format!("/meta/loadedAddresses/{part}")).and_then(Value::as_array) {
            for k in arr {
                keys.push(Pubkey::from_str(k.as_str().unwrap_or_default()).map_err(|_| ResolveError::Missing("loaded key"))?);
            }
        }
    }
    Ok(keys)
}

struct RawIx {
    program: Pubkey,
    accounts: Vec<usize>,
    data: Vec<u8>,
}

fn instructions(tx: &Value, keys: &[Pubkey]) -> Vec<RawIx> {
    let mut out = Vec::new();
    let mut push = |ix: &Value| {
        let Some(pi) = ix.get("programIdIndex").and_then(Value::as_u64) else { return };
        let Some(program) = keys.get(pi as usize).copied() else { return };
        let accounts = ix
            .get("accounts")
            .and_then(Value::as_array)
            .map(|a| a.iter().filter_map(|v| v.as_u64().map(|x| x as usize)).collect())
            .unwrap_or_default();
        let data = ix.get("data").and_then(Value::as_str).and_then(|d| bs58::decode(d).into_vec().ok()).unwrap_or_default();
        out.push(RawIx { program, accounts, data });
    };
    if let Some(ixs) = tx.pointer("/transaction/message/instructions").and_then(Value::as_array) {
        ixs.iter().for_each(&mut push);
    }
    // pools created through a CPI (launchpads, routers) appear as inner instructions
    if let Some(groups) = tx.pointer("/meta/innerInstructions").and_then(Value::as_array) {
        for g in groups {
            if let Some(ixs) = g.get("instructions").and_then(Value::as_array) {
                ixs.iter().for_each(&mut push);
            }
        }
    }
    out
}

fn key_at(keys: &[Pubkey], ix: &RawIx, pos: usize) -> Result<Pubkey, ResolveError> {
    let i = *ix.accounts.get(pos).ok_or(ResolveError::Index(pos))?;
    keys.get(i).copied().ok_or(ResolveError::Index(i))
}

fn u64_at(data: &[u8], offset: usize) -> Result<u64, ResolveError> {
    data.get(offset..offset + 8).map(|b| u64::from_le_bytes(b.try_into().expect("8"))).ok_or(ResolveError::Data)
}

/// Extract the pool from a confirmed transaction that created a Raydium pool.
pub fn resolve_raydium(tx: &Value, kind: RaydiumKind) -> Result<RaydiumPool, ResolveError> {
    let keys = account_keys(tx)?;
    let slot = tx.get("slot").and_then(Value::as_u64).ok_or(ResolveError::Missing("slot"))?;
    let block_time = tx.get("blockTime").and_then(Value::as_i64);
    let ixs = instructions(tx, &keys);
    match kind {
        RaydiumKind::AmmV4 => {
            let ix = ixs
                .iter()
                .find(|ix| ix.program == RAYDIUM_AMM_V4 && ix.data.first() == Some(&AMM_V4_INITIALIZE2) && ix.accounts.len() >= 18)
                .ok_or(ResolveError::NotFound(kind))?;
            // data: [tag u8][nonce u8][open_time u64][init_pc_amount u64][init_coin_amount u64]
            let pc = u64_at(&ix.data, 10)?;
            let coin = u64_at(&ix.data, 18)?;
            Ok(RaydiumPool {
                kind,
                pool: key_at(&keys, ix, 4)?,
                lp_mint: key_at(&keys, ix, 7)?,
                mint_a: key_at(&keys, ix, 8)?,
                mint_b: key_at(&keys, ix, 9)?,
                amount_a: coin,
                amount_b: pc,
                creator: key_at(&keys, ix, 17)?,
                slot,
                block_time,
            })
        }
        RaydiumKind::Cpmm => {
            let ix = ixs
                .iter()
                .find(|ix| ix.program == RAYDIUM_CPMM && ix.data.starts_with(&CPMM_INITIALIZE) && ix.accounts.len() >= 7)
                .ok_or(ResolveError::NotFound(kind))?;
            // args: init_amount_0 u64, init_amount_1 u64, open_time u64
            Ok(RaydiumPool {
                kind,
                pool: key_at(&keys, ix, 3)?,
                mint_a: key_at(&keys, ix, 4)?,
                mint_b: key_at(&keys, ix, 5)?,
                lp_mint: key_at(&keys, ix, 6)?,
                amount_a: u64_at(&ix.data, 8)?,
                amount_b: u64_at(&ix.data, 16)?,
                creator: key_at(&keys, ix, 0)?,
                slot,
                block_time,
            })
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::borsh::anchor_discriminator;

    #[test]
    fn discriminators() {
        assert_eq!(PUMPSWAP_CREATE_POOL, anchor_discriminator("event", "CreatePoolEvent"));
        assert_eq!(CPMM_INITIALIZE, anchor_discriminator("global", "initialize"));
    }
}
