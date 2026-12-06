//! Pump.fun bonding-curve program.
//!
//! Layouts follow the on-chain IDL (`idl/pump.json`); `tests/pump_idl.rs` pins every
//! discriminator, account order and flag used here against it, and the event and
//! account decoders are checked against real mainnet samples.

pub mod accounts;
pub mod curve;
pub mod events;
pub mod ix;

use crate::consts::{ATA_PROGRAM, PUMP_FEE_PROGRAM, PUMP_PROGRAM};
use solana_address::Address as Pubkey;
use std::sync::LazyLock;

pub mod disc {
    //! Anchor discriminators (`sha256("global:<ix>")[..8]`, `sha256("event:<Event>")[..8]`,
    //! `sha256("account:<Account>")[..8]`).
    pub const IX_BUY: [u8; 8] = [0x66, 0x06, 0x3d, 0x12, 0x01, 0xda, 0xeb, 0xea];
    pub const IX_BUY_EXACT_SOL_IN: [u8; 8] = [0x38, 0xfc, 0x74, 0x08, 0x9e, 0xdf, 0xcd, 0x5f];
    pub const IX_SELL: [u8; 8] = [0x33, 0xe6, 0x85, 0xa4, 0x01, 0x7f, 0x83, 0xad];
    pub const EV_CREATE: [u8; 8] = [0x1b, 0x72, 0xa9, 0x4d, 0xde, 0xeb, 0x63, 0x76];
    pub const EV_TRADE: [u8; 8] = [0xbd, 0xdb, 0x7f, 0xd3, 0x4e, 0xe6, 0x61, 0xee];
    pub const EV_COMPLETE: [u8; 8] = [0x5f, 0x72, 0x61, 0x9c, 0xd4, 0x2e, 0x98, 0x08];
    pub const EV_COMPLETE_AMM_MIGRATION: [u8; 8] = [0xbd, 0xe9, 0x5d, 0xb9, 0x5c, 0x94, 0xea, 0x94];
    pub const ACC_BONDING_CURVE: [u8; 8] = [0x17, 0xb7, 0xf8, 0x37, 0x60, 0xd8, 0xac, 0x60];
    pub const ACC_GLOBAL: [u8; 8] = [0xa7, 0xe8, 0xe8, 0xb1, 0xc8, 0x6c, 0x72, 0x7f];
    pub const ACC_FEE_CONFIG: [u8; 8] = [0x8f, 0x34, 0x92, 0xbb, 0xdb, 0x7b, 0x4c, 0x9b];
}

fn pda(seeds: &[&[u8]], program: &Pubkey) -> Pubkey {
    Pubkey::find_program_address(seeds, program).0
}

pub static GLOBAL: LazyLock<Pubkey> = LazyLock::new(|| pda(&[b"global"], &PUMP_PROGRAM));
pub static EVENT_AUTHORITY: LazyLock<Pubkey> = LazyLock::new(|| pda(&[b"__event_authority"], &PUMP_PROGRAM));
pub static GLOBAL_VOLUME_ACCUMULATOR: LazyLock<Pubkey> =
    LazyLock::new(|| pda(&[b"global_volume_accumulator"], &PUMP_PROGRAM));
/// Pump fee program's config for the Pump.fun program: seeds `["fee_config", PUMP_PROGRAM]`.
pub static FEE_CONFIG: LazyLock<Pubkey> =
    LazyLock::new(|| pda(&[b"fee_config", PUMP_PROGRAM.as_array()], &PUMP_FEE_PROGRAM));

pub fn bonding_curve(mint: &Pubkey) -> Pubkey {
    pda(&[b"bonding-curve", mint.as_array()], &PUMP_PROGRAM)
}

/// `["bonding-curve-v2", mint]`: required by the deployed program after the IDL's
/// accounts (read-only; it need not exist). Not in the published IDL (2026-12-06).
pub fn bonding_curve_v2(mint: &Pubkey) -> Pubkey {
    pda(&[b"bonding-curve-v2", mint.as_array()], &PUMP_PROGRAM)
}

pub fn creator_vault(creator: &Pubkey) -> Pubkey {
    pda(&[b"creator-vault", creator.as_array()], &PUMP_PROGRAM)
}

pub fn user_volume_accumulator(user: &Pubkey) -> Pubkey {
    pda(&[b"user_volume_accumulator", user.as_array()], &PUMP_PROGRAM)
}

/// Associated token account of `owner` for `mint` under `token_program`.
pub fn ata(owner: &Pubkey, mint: &Pubkey, token_program: &Pubkey) -> Pubkey {
    pda(&[owner.as_array(), token_program.as_array(), mint.as_array()], &ATA_PROGRAM)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::borsh::anchor_discriminator as d;

    #[test]
    fn discriminators_are_anchor_hashes() {
        assert_eq!(disc::IX_BUY, d("global", "buy"));
        assert_eq!(disc::IX_BUY_EXACT_SOL_IN, d("global", "buy_exact_sol_in"));
        assert_eq!(disc::IX_SELL, d("global", "sell"));
        assert_eq!(disc::EV_CREATE, d("event", "CreateEvent"));
        assert_eq!(disc::EV_TRADE, d("event", "TradeEvent"));
        assert_eq!(disc::EV_COMPLETE, d("event", "CompleteEvent"));
        assert_eq!(disc::EV_COMPLETE_AMM_MIGRATION, d("event", "CompletePumpAmmMigrationEvent"));
        assert_eq!(disc::ACC_BONDING_CURVE, d("account", "BondingCurve"));
        assert_eq!(disc::ACC_GLOBAL, d("account", "Global"));
        assert_eq!(disc::ACC_FEE_CONFIG, d("account", "FeeConfig"));
    }

    #[test]
    fn well_known_pdas() {
        // addresses observed on mainnet (docs/findings, getAccountInfo)
        assert_eq!(GLOBAL.to_string(), "4wTV1YmiEkRvAtNtsSGPtUrqRYQMe5SKy2uB4Jjaxnjf");
        assert_eq!(FEE_CONFIG.to_string(), "8Wf5TiAheLUqBrKXeYg2JtAFFMWtKdG2BSFgqUcPVwTt");
        assert_eq!(EVENT_AUTHORITY.to_string(), "Ce6TQqeHC9p8KetsN6JsjHK7UTZk7nasjjnr7XxXp9F1");
    }
}
