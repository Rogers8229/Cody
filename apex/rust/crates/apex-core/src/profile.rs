//! Aggression profiles (`configs/profiles/*.toml`): the knobs the strategist, risk
//! and execution modules read. Loaded and validated at startup by every agent, so a
//! bad profile fails before any capital moves.
//!
//! Prime directives encoded here:
//! * the Rug Score maps to size and stop distance, never to a veto (every tier has a
//!   positive size multiplier, and some tier covers score 0);
//! * drawdown scales sizes down instead of stopping the desk (only the deepest rung
//!   pauses, and it resumes on its own);
//! * sizing is fractional Kelly (0 < fraction <= 1) on a shrunk edge estimate.

use serde::{Deserialize, Serialize};

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Profile {
    pub name: String,
    pub description: String,
    pub sizing: Sizing,
    /// Sorted by `min_score` descending on load.
    pub rug_tiers: Vec<RugTier>,
    pub drawdown: Vec<DrawdownRung>,
    pub execution: Execution,
    pub exits: Exits,
    pub throughput: Throughput,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Sizing {
    /// Fraction of the Kelly bet (0, 1].
    pub kelly_fraction: f64,
    /// Multiply the estimated edge by this (0, 1] before applying Kelly.
    pub edge_shrinkage: f64,
    pub max_position_pct: f64,
    pub min_position_pct: f64,
    pub max_concurrent_positions: u32,
    /// Sum of open positions' risk, as % of equity.
    pub max_portfolio_heat_pct: f64,
    /// Cap on positions in the same narrative / chain cluster.
    pub max_correlated_positions: u32,
    pub min_order_sol: f64,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct RugTier {
    /// Applies to Rug Scores at or above this (0-100).
    pub min_score: u8,
    pub size_multiplier: f64,
    pub stop_multiplier: f64,
    /// Forced exit after this many seconds; 0 = no time limit beyond `exits`.
    pub max_hold_secs: u64,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct DrawdownRung {
    /// Daily drawdown (positive %, e.g. 10.0 for -10%) at which this rung applies.
    pub at_pct: f64,
    pub size_multiplier: f64,
    /// Pause new entries this long when the rung trips (0 = no pause).
    #[serde(default)]
    pub pause_secs: u64,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Execution {
    pub slippage_bps: u32,
    pub priority_fee_percentile: u8,
    pub max_priority_fee_micro_lamports: u64,
    /// Jito tip in lamports; 0 = no tip.
    pub jito_tip_lamports: u64,
    pub use_bundle: bool,
    /// Simulate the buy-then-sell round trip before entering.
    pub require_round_trip_sim: bool,
    pub order_deadline_ms: u64,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct TakeProfit {
    /// Multiple of entry price (2.0 = 2x).
    pub at_multiple: f64,
    /// Fraction of the *original* position to sell (0, 1].
    pub sell_fraction: f64,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Exits {
    pub take_profit: Vec<TakeProfit>,
    pub trailing_stop_pct: f64,
    pub hard_stop_pct: f64,
    pub max_hold_secs: u64,
    /// Exit at once when pool liquidity drops by this % between observations.
    pub lp_pull_exit_pct: f64,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Throughput {
    /// 0 = uncapped.
    pub max_trades_per_day: u32,
    pub target_trades_per_day: u32,
}

#[derive(Debug, thiserror::Error, PartialEq)]
#[error("profile {profile}: {problem}")]
pub struct ProfileError {
    pub profile: String,
    pub problem: String,
}

impl Profile {
    pub fn parse(toml_text: &str) -> Result<Self, ProfileError> {
        let mut p: Profile =
            toml::from_str(toml_text).map_err(|e| ProfileError { profile: "?".into(), problem: e.to_string() })?;
        p.rug_tiers.sort_by(|a, b| b.min_score.cmp(&a.min_score));
        p.drawdown.sort_by(|a, b| a.at_pct.total_cmp(&b.at_pct));
        p.validate()?;
        Ok(p)
    }

    fn err(&self, problem: impl Into<String>) -> ProfileError {
        ProfileError { profile: self.name.clone(), problem: problem.into() }
    }

    pub fn validate(&self) -> Result<(), ProfileError> {
        let s = &self.sizing;
        if !(s.kelly_fraction > 0.0 && s.kelly_fraction <= 1.0) {
            return Err(self.err("kelly_fraction must be in (0, 1]: above full Kelly the expected log growth turns negative"));
        }
        if !(s.edge_shrinkage > 0.0 && s.edge_shrinkage <= 1.0) {
            return Err(self.err("edge_shrinkage must be in (0, 1]"));
        }
        if !(s.min_position_pct > 0.0 && s.min_position_pct <= s.max_position_pct && s.max_position_pct <= 100.0) {
            return Err(self.err("need 0 < min_position_pct <= max_position_pct <= 100"));
        }
        if s.max_concurrent_positions == 0 || s.max_portfolio_heat_pct <= 0.0 {
            return Err(self.err("concurrency and portfolio heat caps must be positive"));
        }
        if self.rug_tiers.last().map(|t| t.min_score) != Some(0) {
            return Err(self.err("some rug tier must cover score 0 (scores size trades, they never veto them)"));
        }
        if self.rug_tiers.iter().any(|t| t.size_multiplier <= 0.0 || t.stop_multiplier <= 0.0) {
            return Err(self.err("rug tier multipliers must be positive"));
        }
        if self.rug_tiers.windows(2).any(|w| w[0].size_multiplier < w[1].size_multiplier) {
            return Err(self.err("a lower rug score must never get a larger size"));
        }
        if self.drawdown.iter().any(|r| r.size_multiplier <= 0.0 || r.size_multiplier > 1.0) {
            return Err(self.err("drawdown rungs scale size within (0, 1]: they never stop the desk"));
        }
        if self.drawdown.windows(2).any(|w| w[1].size_multiplier > w[0].size_multiplier) {
            return Err(self.err("deeper drawdown must not increase size"));
        }
        let sold: f64 = self.exits.take_profit.iter().map(|t| t.sell_fraction).sum();
        if sold > 1.0 + 1e-9 || self.exits.take_profit.iter().any(|t| t.at_multiple <= 1.0 || t.sell_fraction <= 0.0) {
            return Err(self.err("take-profit ladder must sell at most 100% at multiples above 1x"));
        }
        if self.execution.priority_fee_percentile > 100 {
            return Err(self.err("priority_fee_percentile is 0-100"));
        }
        Ok(())
    }

    /// The tier for a Rug Score (always exists after validation).
    pub fn rug_tier(&self, score: u8) -> &RugTier {
        self.rug_tiers.iter().find(|t| score >= t.min_score).expect("validated: a tier covers 0")
    }

    /// Size multiplier and pause for a daily drawdown (positive %).
    pub fn drawdown_rung(&self, drawdown_pct: f64) -> Option<&DrawdownRung> {
        self.drawdown.iter().rev().find(|r| drawdown_pct >= r.at_pct)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const DIR: &str = concat!(env!("CARGO_MANIFEST_DIR"), "/../../../configs/profiles");

    #[test]
    fn shipped_profiles_are_valid() {
        for name in ["sniper", "machine_gun", "apocalypse"] {
            let text = std::fs::read_to_string(format!("{DIR}/{name}.toml")).unwrap();
            let p = Profile::parse(&text).unwrap_or_else(|e| panic!("{e}"));
            assert_eq!(p.name, name);
            assert_eq!(p.rug_tier(0).min_score, 0);
            assert!(p.rug_tier(100).size_multiplier >= p.rug_tier(0).size_multiplier);
        }
    }

    #[test]
    fn spec_mapping_for_sniper() {
        let p = Profile::parse(&std::fs::read_to_string(format!("{DIR}/sniper.toml")).unwrap()).unwrap();
        let t = |s| p.rug_tier(s);
        assert_eq!((t(85).size_multiplier, t(85).stop_multiplier), (1.0, 0.8));
        assert_eq!((t(60).size_multiplier, t(60).stop_multiplier), (0.5, 1.2));
        assert_eq!((t(30).size_multiplier, t(30).stop_multiplier), (0.2, 2.0));
        assert_eq!((t(5).size_multiplier, t(5).max_hold_secs), (0.05, 60));
        assert_eq!(p.drawdown_rung(5.0), None);
        assert_eq!(p.drawdown_rung(12.0).unwrap().size_multiplier, 0.7);
        assert_eq!(p.drawdown_rung(22.0).unwrap().size_multiplier, 0.4);
        let deep = p.drawdown_rung(31.0).unwrap();
        assert_eq!((deep.size_multiplier, deep.pause_secs), (0.25, 1800));
    }

    #[test]
    fn rejects_unsafe_settings() {
        let base = std::fs::read_to_string(format!("{DIR}/sniper.toml")).unwrap();
        let bad_kelly = base.replace("kelly_fraction = 0.5", "kelly_fraction = 2.0");
        assert!(Profile::parse(&bad_kelly).unwrap_err().problem.contains("kelly"));
        let veto = base.replace("min_score = 0", "min_score = 10");
        assert!(Profile::parse(&veto).unwrap_err().problem.contains("score 0"));
    }
}
