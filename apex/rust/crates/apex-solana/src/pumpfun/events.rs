//! Pump.fun events, decoded from `Program data:` lines attributed to the program.

use super::disc;
use crate::borsh::{BorshError, Reader};
use solana_address::Address as Pubkey;

const MAX_STR: usize = 512;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CreateEvent {
    pub name: String,
    pub symbol: String,
    pub uri: String,
    pub mint: Pubkey,
    pub bonding_curve: Pubkey,
    pub user: Pubkey,
    pub creator: Pubkey,
    pub timestamp: i64,
    pub virtual_token_reserves: u64,
    pub virtual_sol_reserves: u64,
    pub real_token_reserves: u64,
    pub token_total_supply: u64,
    pub token_program: Pubkey,
    pub is_mayhem_mode: bool,
    pub is_cashback_enabled: bool,
    pub quote_mint: Pubkey,
    pub virtual_quote_reserves: u64,
    pub creator_fee_bps: u64,
    pub is_holder_reward: bool,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Shareholder {
    pub address: Pubkey,
    pub share_bps: u16,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct TradeEvent {
    pub mint: Pubkey,
    pub sol_amount: u64,
    pub token_amount: u64,
    pub is_buy: bool,
    pub user: Pubkey,
    pub timestamp: i64,
    /// Post-trade reserves.
    pub virtual_sol_reserves: u64,
    pub virtual_token_reserves: u64,
    pub real_sol_reserves: u64,
    pub real_token_reserves: u64,
    pub fee_recipient: Pubkey,
    pub fee_basis_points: u64,
    pub fee: u64,
    pub creator: Pubkey,
    pub creator_fee_basis_points: u64,
    pub creator_fee: u64,
    pub track_volume: bool,
    pub total_unclaimed_tokens: u64,
    pub total_claimed_tokens: u64,
    pub current_sol_volume: u64,
    pub last_update_timestamp: i64,
    pub ix_name: String,
    pub mayhem_mode: bool,
    pub cashback_fee_basis_points: u64,
    pub cashback: u64,
    pub buyback_fee_basis_points: u64,
    pub buyback_fee: u64,
    pub shareholders: Vec<Shareholder>,
    pub quote_mint: Pubkey,
    pub quote_amount: u64,
    pub virtual_quote_reserves: u64,
    pub real_quote_reserves: u64,
    pub holder_rewards_bps: u64,
    pub holder_rewards: u64,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CompleteEvent {
    pub user: Pubkey,
    pub mint: Pubkey,
    pub bonding_curve: Pubkey,
    pub timestamp: i64,
    pub quote_mint: Pubkey,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CompletePumpAmmMigrationEvent {
    pub user: Pubkey,
    pub mint: Pubkey,
    pub mint_amount: u64,
    pub sol_amount: u64,
    pub pool_migration_fee: u64,
    pub bonding_curve: Pubkey,
    pub timestamp: i64,
    pub pool: Pubkey,
    pub quote_mint: Pubkey,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum PumpEvent {
    Create(Box<CreateEvent>),
    Trade(Box<TradeEvent>),
    Complete(CompleteEvent),
    Migrated(CompletePumpAmmMigrationEvent),
}

impl CreateEvent {
    pub fn decode(data: &[u8]) -> Result<Self, BorshError> {
        let mut r = Reader::with_discriminator(data, &disc::EV_CREATE)?;
        Ok(Self {
            name: r.string(MAX_STR)?,
            symbol: r.string(MAX_STR)?,
            uri: r.string(MAX_STR * 4)?,
            mint: r.pubkey()?,
            bonding_curve: r.pubkey()?,
            user: r.pubkey()?,
            creator: r.pubkey()?,
            timestamp: r.i64()?,
            virtual_token_reserves: r.u64()?,
            virtual_sol_reserves: r.u64()?,
            real_token_reserves: r.u64()?,
            token_total_supply: r.u64()?,
            token_program: r.pubkey()?,
            is_mayhem_mode: r.bool()?,
            is_cashback_enabled: r.bool()?,
            quote_mint: r.pubkey()?,
            virtual_quote_reserves: r.u64()?,
            creator_fee_bps: r.u64()?,
            is_holder_reward: r.bool()?,
        })
    }
}

impl TradeEvent {
    pub fn decode(data: &[u8]) -> Result<Self, BorshError> {
        let mut r = Reader::with_discriminator(data, &disc::EV_TRADE)?;
        Ok(Self {
            mint: r.pubkey()?,
            sol_amount: r.u64()?,
            token_amount: r.u64()?,
            is_buy: r.bool()?,
            user: r.pubkey()?,
            timestamp: r.i64()?,
            virtual_sol_reserves: r.u64()?,
            virtual_token_reserves: r.u64()?,
            real_sol_reserves: r.u64()?,
            real_token_reserves: r.u64()?,
            fee_recipient: r.pubkey()?,
            fee_basis_points: r.u64()?,
            fee: r.u64()?,
            creator: r.pubkey()?,
            creator_fee_basis_points: r.u64()?,
            creator_fee: r.u64()?,
            track_volume: r.bool()?,
            total_unclaimed_tokens: r.u64()?,
            total_claimed_tokens: r.u64()?,
            current_sol_volume: r.u64()?,
            last_update_timestamp: r.i64()?,
            ix_name: r.string(64)?,
            mayhem_mode: r.bool()?,
            cashback_fee_basis_points: r.u64()?,
            cashback: r.u64()?,
            buyback_fee_basis_points: r.u64()?,
            buyback_fee: r.u64()?,
            shareholders: {
                let n = r.vec_len(256)?;
                (0..n).map(|_| Ok(Shareholder { address: r.pubkey()?, share_bps: r.u16()? })).collect::<Result<_, BorshError>>()?
            },
            quote_mint: r.pubkey()?,
            quote_amount: r.u64()?,
            virtual_quote_reserves: r.u64()?,
            real_quote_reserves: r.u64()?,
            holder_rewards_bps: r.u64()?,
            holder_rewards: r.u64()?,
        })
    }

    /// Reserves before this trade (the event reports post-trade reserves).
    pub fn pre_trade_reserves(&self) -> (u64, u64) {
        if self.is_buy {
            (self.virtual_sol_reserves.saturating_sub(self.sol_amount), self.virtual_token_reserves.saturating_add(self.token_amount))
        } else {
            (self.virtual_sol_reserves.saturating_add(self.sol_amount), self.virtual_token_reserves.saturating_sub(self.token_amount))
        }
    }
}

impl CompleteEvent {
    pub fn decode(data: &[u8]) -> Result<Self, BorshError> {
        let mut r = Reader::with_discriminator(data, &disc::EV_COMPLETE)?;
        Ok(Self { user: r.pubkey()?, mint: r.pubkey()?, bonding_curve: r.pubkey()?, timestamp: r.i64()?, quote_mint: r.pubkey()? })
    }
}

impl CompletePumpAmmMigrationEvent {
    pub fn decode(data: &[u8]) -> Result<Self, BorshError> {
        let mut r = Reader::with_discriminator(data, &disc::EV_COMPLETE_AMM_MIGRATION)?;
        Ok(Self {
            user: r.pubkey()?,
            mint: r.pubkey()?,
            mint_amount: r.u64()?,
            sol_amount: r.u64()?,
            pool_migration_fee: r.u64()?,
            bonding_curve: r.pubkey()?,
            timestamp: r.i64()?,
            pool: r.pubkey()?,
            quote_mint: r.pubkey()?,
        })
    }
}

/// Decode a Pump.fun event; `Ok(None)` for events this adapter does not use.
pub fn decode(data: &[u8]) -> Result<Option<PumpEvent>, BorshError> {
    if data.len() < 8 {
        return Ok(None);
    }
    let d: [u8; 8] = data[..8].try_into().expect("8 bytes");
    Ok(Some(match d {
        disc::EV_CREATE => PumpEvent::Create(Box::new(CreateEvent::decode(data)?)),
        disc::EV_TRADE => PumpEvent::Trade(Box::new(TradeEvent::decode(data)?)),
        disc::EV_COMPLETE => PumpEvent::Complete(CompleteEvent::decode(data)?),
        disc::EV_COMPLETE_AMM_MIGRATION => PumpEvent::Migrated(CompletePumpAmmMigrationEvent::decode(data)?),
        _ => return Ok(None),
    }))
}
