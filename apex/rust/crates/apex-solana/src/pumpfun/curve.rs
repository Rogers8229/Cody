//! Bonding-curve pricing and fees.
//!
//! The formulas reproduce on-chain amounts to the lamport (validated on live
//! mainnet trades, docs/findings #5/#6; `tests/pump_mainnet.rs` replays the committed
//! samples): exact-token `buy` cost, `sell` output, and ceil-rounded fees.
//!
//! Local quoting is refused for curves whose pricing does not follow these formulas:
//! completed curves, mayhem-mode curves and non-SOL-quoted curves (findings #7/#8).

use super::accounts::{BondingCurve, FeeConfig, Fees};
use super::events::{CreateEvent, TradeEvent};
use crate::consts::WSOL_MINT;
use solana_address::Address as Pubkey;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CurveState {
    pub mint: Pubkey,
    pub bonding_curve: Pubkey,
    pub creator: Pubkey,
    pub token_program: Pubkey,
    pub virtual_token: u64,
    pub virtual_quote: u64,
    pub real_token: u64,
    pub real_quote: u64,
    pub token_total_supply: u64,
    pub complete: bool,
    pub mayhem: bool,
    /// Default pubkey for SOL-quoted curves.
    pub quote_mint: Pubkey,
    /// Per-curve creator fee; 0 means "use the fee tier".
    pub creator_fee_bps: u64,
    /// Slot of the observation this state reflects.
    pub slot: u64,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, thiserror::Error)]
pub enum NotQuotable {
    #[error("curve is complete (trade on the AMM instead)")]
    Complete,
    #[error("mayhem-mode curve: pricing does not follow the standard curve")]
    Mayhem,
    #[error("curve is quoted in a non-SOL mint")]
    NonSolQuote,
    #[error("no tokens left on the curve")]
    SoldOut,
}

impl CurveState {
    pub fn from_create(e: &CreateEvent, slot: u64) -> Self {
        Self {
            mint: e.mint,
            bonding_curve: e.bonding_curve,
            creator: e.creator,
            token_program: e.token_program,
            virtual_token: e.virtual_token_reserves,
            virtual_quote: if e.virtual_quote_reserves > 0 { e.virtual_quote_reserves } else { e.virtual_sol_reserves },
            real_token: e.real_token_reserves,
            real_quote: 0,
            token_total_supply: e.token_total_supply,
            complete: false,
            mayhem: e.is_mayhem_mode,
            quote_mint: e.quote_mint,
            creator_fee_bps: e.creator_fee_bps,
            slot,
        }
    }

    pub fn from_account(mint: Pubkey, bonding_curve: Pubkey, token_program: Pubkey, a: &BondingCurve, slot: u64) -> Self {
        Self {
            mint,
            bonding_curve,
            creator: a.creator,
            token_program,
            virtual_token: a.virtual_token_reserves,
            virtual_quote: a.virtual_quote_reserves,
            real_token: a.real_token_reserves,
            real_quote: a.real_quote_reserves,
            token_total_supply: a.token_total_supply,
            complete: a.complete,
            mayhem: a.is_mayhem_mode,
            quote_mint: a.quote_mint,
            creator_fee_bps: a.creator_fee_bps,
            slot,
        }
    }

    /// Fold in a trade on this curve (events carry post-trade reserves).
    pub fn apply_trade(&mut self, t: &TradeEvent, slot: u64) {
        if slot < self.slot {
            return; // stale: an older trade delivered late
        }
        self.virtual_token = t.virtual_token_reserves;
        self.virtual_quote = if t.virtual_quote_reserves > 0 { t.virtual_quote_reserves } else { t.virtual_sol_reserves };
        self.real_token = t.real_token_reserves;
        self.real_quote = if t.real_quote_reserves > 0 { t.real_quote_reserves } else { t.real_sol_reserves };
        self.mayhem |= t.mayhem_mode;
        self.slot = slot;
        if self.real_token == 0 {
            self.complete = true;
        }
    }

    pub fn is_sol_quoted(&self) -> bool {
        self.quote_mint == Pubkey::default() || self.quote_mint == WSOL_MINT
    }

    pub fn check_quotable(&self) -> Result<(), NotQuotable> {
        if self.complete {
            Err(NotQuotable::Complete)
        } else if self.mayhem {
            Err(NotQuotable::Mayhem)
        } else if !self.is_sol_quoted() {
            Err(NotQuotable::NonSolQuote)
        } else if self.real_token == 0 {
            Err(NotQuotable::SoldOut)
        } else {
            Ok(())
        }
    }

    /// Lamports (before fees) to buy exactly `tokens`: `vs*vt / (vt - tokens) + 1 - vs`.
    pub fn buy_cost(&self, tokens: u64) -> Option<u64> {
        if tokens == 0 || tokens > self.real_token || tokens >= self.virtual_token {
            return None;
        }
        let n = self.virtual_quote as u128 * self.virtual_token as u128;
        let r = n / (self.virtual_token - tokens) as u128 + 1;
        u64::try_from(r - self.virtual_quote as u128).ok()
    }

    /// The most tokens whose pre-fee cost is at most `lamports`.
    pub fn tokens_for(&self, lamports: u64) -> u64 {
        if lamports == 0 || self.virtual_token == 0 {
            return 0;
        }
        let n = self.virtual_quote as u128 * self.virtual_token as u128;
        let after = n / (self.virtual_quote as u128 + lamports as u128);
        let mut t = (self.virtual_token as u128).saturating_sub(after).min(self.real_token as u128) as u64;
        while t > 0 && self.buy_cost(t).is_none_or(|c| c > lamports) {
            t -= 1;
        }
        t
    }

    /// Lamports (before fees) received for selling `tokens`: `tokens*vs / (vt + tokens)`.
    pub fn sell_output(&self, tokens: u64) -> u64 {
        if tokens == 0 {
            return 0;
        }
        (tokens as u128 * self.virtual_quote as u128 / (self.virtual_token as u128 + tokens as u128)) as u64
    }

    /// Market cap in lamports at the current spot price.
    pub fn market_cap_lamports(&self) -> u128 {
        if self.virtual_token == 0 {
            return 0;
        }
        self.virtual_quote as u128 * self.token_total_supply as u128 / self.virtual_token as u128
    }
}

/// Fee rates applied to a trade, in basis points of the pre-fee lamport amount.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct FeeRates {
    pub protocol_bps: u64,
    pub creator_bps: u64,
}

impl FeeRates {
    pub fn total_bps(&self) -> u64 {
        self.protocol_bps + self.creator_bps
    }

    /// `(protocol_fee, creator_fee)`, each rounded up (as on chain).
    pub fn fees_on(&self, lamports: u64) -> (u64, u64) {
        let ceil = |bps: u64| ((lamports as u128 * bps as u128).div_ceil(10_000)) as u64;
        (ceil(self.protocol_bps), ceil(self.creator_bps))
    }
}

/// The fee schedule from the Pump fee program's `FeeConfig`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct FeeSchedule {
    flat: Fees,
    tiers: Vec<(u128, Fees)>,
}

impl FeeSchedule {
    pub fn from_config(c: &FeeConfig) -> Self {
        let mut tiers: Vec<(u128, Fees)> = c.fee_tiers.iter().map(|t| (t.market_cap_lamports_threshold, t.fees)).collect();
        tiers.sort_by_key(|t| t.0);
        Self { flat: c.flat_fees, tiers }
    }

    /// The schedule observed on mainnet on 2026-12-06 (protocol 95 + creator 30 bps),
    /// used until the live `FeeConfig` has been fetched.
    pub fn observed_default() -> Self {
        let f = Fees { lp_fee_bps: 0, protocol_fee_bps: 95, creator_fee_bps: 30 };
        Self { flat: f, tiers: vec![(0, f)] }
    }

    /// Rates for a trade on `curve`. Tier = highest threshold at or below the curve's
    /// market cap (assumption: only one tier exists on mainnet today, so tier
    /// selection could not be observed). A per-curve creator fee overrides the tier's.
    pub fn rates(&self, curve: &CurveState) -> FeeRates {
        let mcap = curve.market_cap_lamports();
        let fees = self.tiers.iter().rev().find(|(t, _)| *t <= mcap).map(|(_, f)| *f).unwrap_or(self.flat);
        FeeRates {
            protocol_bps: fees.protocol_fee_bps,
            creator_bps: if curve.creator_fee_bps > 0 { curve.creator_fee_bps } else { fees.creator_fee_bps },
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct BuyQuote {
    pub tokens_out: u64,
    /// Pre-fee lamports into the curve.
    pub sol_cost: u64,
    pub protocol_fee: u64,
    pub creator_fee: u64,
    /// `sol_cost + fees`: what the buy costs at the quoted state.
    pub total_cost: u64,
    /// Ceiling passed to the program: `total_cost` plus slippage tolerance.
    pub max_sol_cost: u64,
    pub price_impact_bps: u32,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SellQuote {
    pub tokens_in: u64,
    pub sol_gross: u64,
    pub protocol_fee: u64,
    pub creator_fee: u64,
    pub sol_net: u64,
    /// Floor passed to the program: `sol_net` minus slippage tolerance.
    pub min_sol_output: u64,
    pub price_impact_bps: u32,
}

fn impact_bps(spot_num: u128, spot_den: u128, exec_num: u128, exec_den: u128) -> u32 {
    // |exec/spot - 1| in bps, exec and spot as fractions lamports/token
    if spot_num == 0 || exec_den == 0 || spot_den == 0 {
        return 0;
    }
    let spot = spot_num * exec_den;
    let exec = exec_num * spot_den;
    let diff = spot.abs_diff(exec);
    (diff.saturating_mul(10_000) / spot).min(u32::MAX as u128) as u32
}

/// Spend at most `total_lamports` (fees included) on `curve`.
pub fn quote_buy(curve: &CurveState, rates: FeeRates, total_lamports: u64, slippage_bps: u32) -> Result<BuyQuote, NotQuotable> {
    curve.check_quotable()?;
    let budget = (total_lamports as u128 * 10_000 / (10_000 + rates.total_bps() as u128)) as u64;
    let mut tokens = curve.tokens_for(budget);
    loop {
        if tokens == 0 {
            return Err(NotQuotable::SoldOut);
        }
        let cost = curve.buy_cost(tokens).ok_or(NotQuotable::SoldOut)?;
        let (p, c) = rates.fees_on(cost);
        let total = cost + p + c;
        if total <= total_lamports {
            let max_sol_cost = (total as u128 * (10_000 + slippage_bps as u128)).div_ceil(10_000) as u64;
            return Ok(BuyQuote {
                tokens_out: tokens,
                sol_cost: cost,
                protocol_fee: p,
                creator_fee: c,
                total_cost: total,
                max_sol_cost,
                price_impact_bps: impact_bps(curve.virtual_quote as u128, curve.virtual_token as u128, cost as u128, tokens as u128),
            });
        }
        // Rounding put us a hair over budget: step down.
        tokens -= (tokens / 100_000).max(1);
    }
}

/// Sell exactly `tokens` on `curve`.
pub fn quote_sell(curve: &CurveState, rates: FeeRates, tokens: u64, slippage_bps: u32) -> Result<SellQuote, NotQuotable> {
    curve.check_quotable().or_else(|e| if e == NotQuotable::SoldOut { Ok(()) } else { Err(e) })?;
    let gross = curve.sell_output(tokens);
    let (p, c) = rates.fees_on(gross);
    let net = gross.saturating_sub(p + c);
    let min_sol_output = (net as u128 * (10_000u128.saturating_sub(slippage_bps as u128)) / 10_000) as u64;
    Ok(SellQuote {
        tokens_in: tokens,
        sol_gross: gross,
        protocol_fee: p,
        creator_fee: c,
        sol_net: net,
        min_sol_output,
        price_impact_bps: impact_bps(curve.virtual_quote as u128, curve.virtual_token as u128, gross as u128, tokens as u128),
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn fresh() -> CurveState {
        CurveState {
            mint: Pubkey::default(),
            bonding_curve: Pubkey::default(),
            creator: Pubkey::default(),
            token_program: Pubkey::default(),
            virtual_token: 1_073_000_000_000_000,
            virtual_quote: 30_000_000_000,
            real_token: 793_100_000_000_000,
            real_quote: 0,
            token_total_supply: 1_000_000_000_000_000,
            complete: false,
            mayhem: false,
            quote_mint: Pubkey::default(),
            creator_fee_bps: 0,
            slot: 1,
        }
    }

    #[test]
    fn buy_cost_and_inverse_agree() {
        let c = fresh();
        for lamports in [1_000u64, 10_000_000, 1_000_000_000, 50_000_000_000] {
            let t = c.tokens_for(lamports);
            assert!(t > 0);
            assert!(c.buy_cost(t).unwrap() <= lamports, "{lamports}");
            if t < c.real_token {
                assert!(c.buy_cost(t + 1).unwrap() > lamports, "tokens_for is the maximum for {lamports}");
            }
        }
        assert!(c.buy_cost(c.real_token + 1).is_none(), "cannot buy past the real reserves");
    }

    #[test]
    fn quotes_respect_budget_fees_and_slippage() {
        let c = fresh();
        let rates = FeeSchedule::observed_default().rates(&c);
        assert_eq!(rates, FeeRates { protocol_bps: 95, creator_bps: 30 });
        let q = quote_buy(&c, rates, 100_000_000, 500).unwrap();
        assert!(q.total_cost <= 100_000_000);
        assert!(q.total_cost > 99_990_000, "spends essentially the whole budget: {}", q.total_cost);
        assert_eq!(q.total_cost, q.sol_cost + q.protocol_fee + q.creator_fee);
        assert_eq!(q.max_sol_cost, (q.total_cost as u128 * 10_500).div_ceil(10_000) as u64);
        let s = quote_sell(&c, rates, q.tokens_out, 300).unwrap();
        assert!(s.sol_net < q.total_cost, "a round trip loses fees");
        assert!(s.min_sol_output <= s.sol_net);
    }

    #[test]
    fn refuses_nonstandard_curves() {
        let rates = FeeRates { protocol_bps: 95, creator_bps: 30 };
        let mut c = fresh();
        c.mayhem = true;
        assert_eq!(quote_buy(&c, rates, 1_000_000, 100), Err(NotQuotable::Mayhem));
        let mut c = fresh();
        c.quote_mint = crate::consts::USDC_MINT;
        assert_eq!(quote_buy(&c, rates, 1_000_000, 100), Err(NotQuotable::NonSolQuote));
        let mut c = fresh();
        c.complete = true;
        assert_eq!(quote_buy(&c, rates, 1_000_000, 100), Err(NotQuotable::Complete));
    }

    #[test]
    fn fees_round_up() {
        let r = FeeRates { protocol_bps: 95, creator_bps: 30 };
        // values from a live trade: 39674 lamports -> fee 377, creator fee 120
        assert_eq!(r.fees_on(39_674), (377, 120));
        assert_eq!(r.fees_on(0), (0, 0));
    }
}
