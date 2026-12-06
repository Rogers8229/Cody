//! Pump.fun instruction builders: account order and flags exactly as the IDL
//! (pinned by `tests/pump_idl.rs`), followed by the two remaining accounts the
//! deployed program requires but the published IDL does not list (observed on live
//! `sell` instructions and confirmed by simulation, 2026-12-06):
//!
//! 1. `["bonding-curve-v2", mint]` PDA, read-only;
//! 2. one of `Global.buyback_fee_recipients` (a `BuybackVault`), writable.

use super::{bonding_curve_v2, disc, ata, creator_vault, user_volume_accumulator, EVENT_AUTHORITY, FEE_CONFIG, GLOBAL, GLOBAL_VOLUME_ACCUMULATOR};
use crate::consts::{PUMP_FEE_PROGRAM, PUMP_PROGRAM, SYSTEM_PROGRAM};
use solana_address::Address as Pubkey;
use solana_instruction::{AccountMeta, Instruction};

/// Every account a buy or sell touches, derived once per (mint, user).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct TradeAccounts {
    pub mint: Pubkey,
    pub bonding_curve: Pubkey,
    pub associated_bonding_curve: Pubkey,
    pub token_program: Pubkey,
    pub creator_vault: Pubkey,
    pub fee_recipient: Pubkey,
    pub user: Pubkey,
    pub user_ata: Pubkey,
    pub user_volume_accumulator: Pubkey,
    pub bonding_curve_v2: Pubkey,
    pub buyback_fee_recipient: Pubkey,
}

impl TradeAccounts {
    pub fn derive(
        mint: Pubkey,
        bonding_curve: Pubkey,
        creator: Pubkey,
        token_program: Pubkey,
        user: Pubkey,
        fee_recipient: Pubkey,
        buyback_fee_recipient: Pubkey,
    ) -> Self {
        Self {
            bonding_curve_v2: bonding_curve_v2(&mint),
            buyback_fee_recipient,
            associated_bonding_curve: ata(&bonding_curve, &mint, &token_program),
            creator_vault: creator_vault(&creator),
            user_ata: ata(&user, &mint, &token_program),
            user_volume_accumulator: user_volume_accumulator(&user),
            mint,
            bonding_curve,
            token_program,
            fee_recipient,
            user,
        }
    }

    fn head(&self) -> Vec<AccountMeta> {
        vec![
            AccountMeta::new_readonly(*GLOBAL, false),
            AccountMeta::new(self.fee_recipient, false),
            AccountMeta::new_readonly(self.mint, false),
            AccountMeta::new(self.bonding_curve, false),
            AccountMeta::new(self.associated_bonding_curve, false),
            AccountMeta::new(self.user_ata, false),
            AccountMeta::new(self.user, true),
            AccountMeta::new_readonly(SYSTEM_PROGRAM, false),
        ]
    }

    fn buy_accounts(&self) -> Vec<AccountMeta> {
        let mut a = self.head();
        a.extend([
            AccountMeta::new_readonly(self.token_program, false),
            AccountMeta::new(self.creator_vault, false),
            AccountMeta::new_readonly(*EVENT_AUTHORITY, false),
            AccountMeta::new_readonly(PUMP_PROGRAM, false),
            AccountMeta::new_readonly(*GLOBAL_VOLUME_ACCUMULATOR, false),
            AccountMeta::new(self.user_volume_accumulator, false),
            AccountMeta::new_readonly(*FEE_CONFIG, false),
            AccountMeta::new_readonly(PUMP_FEE_PROGRAM, false),
        ]);
        a.extend(self.remaining());
        a
    }

    /// Accounts the deployed program reads after the IDL's list.
    pub fn remaining(&self) -> [AccountMeta; 2] {
        [AccountMeta::new_readonly(self.bonding_curve_v2, false), AccountMeta::new(self.buyback_fee_recipient, false)]
    }
}

/// `buy(amount, max_sol_cost, track_volume)`: receive exactly `tokens`, paying at most
/// `max_sol_cost` lamports including fees.
pub fn buy(acc: &TradeAccounts, tokens: u64, max_sol_cost: u64, track_volume: bool) -> Instruction {
    let mut data = Vec::with_capacity(25);
    data.extend_from_slice(&disc::IX_BUY);
    data.extend_from_slice(&tokens.to_le_bytes());
    data.extend_from_slice(&max_sol_cost.to_le_bytes());
    data.push(track_volume as u8);
    Instruction { program_id: PUMP_PROGRAM, accounts: acc.buy_accounts(), data }
}

/// `buy_exact_sol_in(spendable_sol_in, min_tokens_out, track_volume)`.
pub fn buy_exact_sol_in(acc: &TradeAccounts, spendable_sol_in: u64, min_tokens_out: u64, track_volume: bool) -> Instruction {
    let mut data = Vec::with_capacity(25);
    data.extend_from_slice(&disc::IX_BUY_EXACT_SOL_IN);
    data.extend_from_slice(&spendable_sol_in.to_le_bytes());
    data.extend_from_slice(&min_tokens_out.to_le_bytes());
    data.push(track_volume as u8);
    Instruction { program_id: PUMP_PROGRAM, accounts: acc.buy_accounts(), data }
}

/// `sell(amount, min_sol_output)`. Note the IDL order: `creator_vault` precedes
/// `token_program` here, the reverse of `buy`.
pub fn sell(acc: &TradeAccounts, tokens: u64, min_sol_output: u64) -> Instruction {
    let mut accounts = acc.head();
    accounts.extend([
        AccountMeta::new(acc.creator_vault, false),
        AccountMeta::new_readonly(acc.token_program, false),
        AccountMeta::new_readonly(*EVENT_AUTHORITY, false),
        AccountMeta::new_readonly(PUMP_PROGRAM, false),
        AccountMeta::new_readonly(*FEE_CONFIG, false),
        AccountMeta::new_readonly(PUMP_FEE_PROGRAM, false),
    ]);
    accounts.extend(acc.remaining());
    let mut data = Vec::with_capacity(24);
    data.extend_from_slice(&disc::IX_SELL);
    data.extend_from_slice(&tokens.to_le_bytes());
    data.extend_from_slice(&min_sol_output.to_le_bytes());
    Instruction { program_id: PUMP_PROGRAM, accounts, data }
}
