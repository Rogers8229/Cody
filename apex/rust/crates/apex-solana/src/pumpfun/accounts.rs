//! Pump.fun account decoders (`Global`, `BondingCurve`, `FeeConfig`).

use super::disc;
use crate::borsh::{BorshError, Reader};
use solana_address::Address as Pubkey;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Global {
    pub initialized: bool,
    pub authority: Pubkey,
    pub fee_recipient: Pubkey,
    pub initial_virtual_token_reserves: u64,
    pub initial_virtual_sol_reserves: u64,
    pub initial_real_token_reserves: u64,
    pub token_total_supply: u64,
    pub fee_basis_points: u64,
    pub withdraw_authority: Pubkey,
    pub enable_migrate: bool,
    pub pool_migration_fee: u64,
    pub creator_fee_basis_points: u64,
    pub fee_recipients: [Pubkey; 7],
    pub set_creator_authority: Pubkey,
    pub admin_set_creator_authority: Pubkey,
    pub create_v2_enabled: bool,
    pub whitelist_pda: Pubkey,
    pub reserved_fee_recipient: Pubkey,
    pub mayhem_mode_enabled: bool,
    pub reserved_fee_recipients: [Pubkey; 7],
    pub is_cashback_enabled: bool,
    pub buyback_fee_recipients: [Pubkey; 8],
    pub buyback_basis_points: u64,
    pub initial_virtual_quote_reserves: u64,
    pub whitelisted_quote_mints: [Pubkey; 1],
    pub creator_fee_configurable: bool,
    pub max_configurable_creator_fee_bps: u64,
    pub holder_reward_claim_authority: Pubkey,
    pub is_holder_reward_enabled: bool,
}

fn keys<const N: usize>(r: &mut Reader) -> Result<[Pubkey; N], BorshError> {
    let mut out = [Pubkey::default(); N];
    for k in out.iter_mut() {
        *k = r.pubkey()?;
    }
    Ok(out)
}

impl Global {
    pub fn decode(data: &[u8]) -> Result<Self, BorshError> {
        let mut r = Reader::with_discriminator(data, &disc::ACC_GLOBAL)?;
        Ok(Self {
            initialized: r.bool()?,
            authority: r.pubkey()?,
            fee_recipient: r.pubkey()?,
            initial_virtual_token_reserves: r.u64()?,
            initial_virtual_sol_reserves: r.u64()?,
            initial_real_token_reserves: r.u64()?,
            token_total_supply: r.u64()?,
            fee_basis_points: r.u64()?,
            withdraw_authority: r.pubkey()?,
            enable_migrate: r.bool()?,
            pool_migration_fee: r.u64()?,
            creator_fee_basis_points: r.u64()?,
            fee_recipients: keys(&mut r)?,
            set_creator_authority: r.pubkey()?,
            admin_set_creator_authority: r.pubkey()?,
            create_v2_enabled: r.bool()?,
            whitelist_pda: r.pubkey()?,
            reserved_fee_recipient: r.pubkey()?,
            mayhem_mode_enabled: r.bool()?,
            reserved_fee_recipients: keys(&mut r)?,
            is_cashback_enabled: r.bool()?,
            buyback_fee_recipients: keys(&mut r)?,
            buyback_basis_points: r.u64()?,
            initial_virtual_quote_reserves: r.u64()?,
            whitelisted_quote_mints: keys(&mut r)?,
            creator_fee_configurable: r.bool()?,
            max_configurable_creator_fee_bps: r.u64()?,
            holder_reward_claim_authority: r.pubkey()?,
            is_holder_reward_enabled: r.bool()?,
        })
    }

    /// Fee recipients accepted for ordinary (non-mayhem) curves. Spreading buys across
    /// them reduces write-lock contention with other traders.
    pub fn normal_fee_recipients(&self) -> Vec<Pubkey> {
        std::iter::once(self.fee_recipient)
            .chain(self.fee_recipients.iter().copied())
            .filter(|k| *k != Pubkey::default())
            .collect()
    }

    /// Buyback vaults (Pump fee program `BuybackVault` accounts). The deployed program
    /// requires one of them, writable, after the IDL's accounts on `buy` and `sell`
    /// (error 6062 `BuybackFeeRecipientMissing` otherwise).
    pub fn buyback_recipients(&self) -> Vec<Pubkey> {
        self.buyback_fee_recipients.iter().copied().filter(|k| *k != Pubkey::default()).collect()
    }

    /// Fee recipients for mayhem-mode curves.
    pub fn mayhem_fee_recipients(&self) -> Vec<Pubkey> {
        std::iter::once(self.reserved_fee_recipient)
            .chain(self.reserved_fee_recipients.iter().copied())
            .filter(|k| *k != Pubkey::default())
            .collect()
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct BondingCurve {
    pub virtual_token_reserves: u64,
    pub virtual_quote_reserves: u64,
    pub real_token_reserves: u64,
    pub real_quote_reserves: u64,
    pub token_total_supply: u64,
    pub complete: bool,
    pub creator: Pubkey,
    pub is_mayhem_mode: bool,
    pub is_cashback_coin: bool,
    /// Default pubkey (all zeros) for SOL-quoted curves.
    pub quote_mint: Pubkey,
    /// Per-curve creator fee; 0 means "use the fee tier".
    pub creator_fee_bps: u64,
    pub can_edit_creator_fee: bool,
    pub is_holder_reward: bool,
}

impl BondingCurve {
    pub fn decode(data: &[u8]) -> Result<Self, BorshError> {
        let mut r = Reader::with_discriminator(data, &disc::ACC_BONDING_CURVE)?;
        Ok(Self {
            virtual_token_reserves: r.u64()?,
            virtual_quote_reserves: r.u64()?,
            real_token_reserves: r.u64()?,
            real_quote_reserves: r.u64()?,
            token_total_supply: r.u64()?,
            complete: r.bool()?,
            creator: r.pubkey()?,
            is_mayhem_mode: r.bool()?,
            is_cashback_coin: r.bool()?,
            quote_mint: r.pubkey()?,
            creator_fee_bps: r.u64()?,
            can_edit_creator_fee: r.bool()?,
            is_holder_reward: r.bool()?,
        })
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub struct Fees {
    pub lp_fee_bps: u64,
    pub protocol_fee_bps: u64,
    pub creator_fee_bps: u64,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct FeeTier {
    pub market_cap_lamports_threshold: u128,
    pub fees: Fees,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct FeeConfig {
    pub bump: u8,
    pub admin: Pubkey,
    pub flat_fees: Fees,
    pub fee_tiers: Vec<FeeTier>,
    pub stable_fee_tiers: Vec<FeeTier>,
    pub exotic_flat_fees: Fees,
}

fn fees(r: &mut Reader) -> Result<Fees, BorshError> {
    Ok(Fees { lp_fee_bps: r.u64()?, protocol_fee_bps: r.u64()?, creator_fee_bps: r.u64()? })
}

fn tiers(r: &mut Reader) -> Result<Vec<FeeTier>, BorshError> {
    let n = r.vec_len(64)?;
    (0..n).map(|_| Ok(FeeTier { market_cap_lamports_threshold: r.u128()?, fees: fees(r)? })).collect()
}

impl FeeConfig {
    pub fn decode(data: &[u8]) -> Result<Self, BorshError> {
        let mut r = Reader::with_discriminator(data, &disc::ACC_FEE_CONFIG)?;
        Ok(Self {
            bump: r.u8()?,
            admin: r.pubkey()?,
            flat_fees: fees(&mut r)?,
            fee_tiers: tiers(&mut r)?,
            stable_fee_tiers: tiers(&mut r)?,
            exotic_flat_fees: fees(&mut r)?,
        })
    }
}
