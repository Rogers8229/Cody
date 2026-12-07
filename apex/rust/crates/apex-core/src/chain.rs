//! Chains, venues, commitment levels.

use serde::{Deserialize, Serialize};
use std::fmt;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Chain {
    Solana,
    Ethereum,
    Base,
    Bsc,
}

impl Chain {
    /// Lowercase token used in bus subjects (`apex.signal.token.<chain>`).
    pub const fn as_str(self) -> &'static str {
        match self {
            Chain::Solana => "solana",
            Chain::Ethereum => "ethereum",
            Chain::Base => "base",
            Chain::Bsc => "bsc",
        }
    }
}

impl fmt::Display for Chain {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

/// Where a token trades or launched.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Venue {
    /// Pump.fun bonding curve (Solana).
    #[serde(rename = "pumpfun")]
    PumpFun,
    /// PumpSwap AMM, where Pump.fun curves graduate (Solana).
    #[serde(rename = "pumpswap")]
    PumpSwap,
    RaydiumAmmV4,
    RaydiumCpmm,
    /// Jupiter-routed: any venue the aggregator reaches.
    Jupiter,
    UniswapV2,
    UniswapV3,
    Aerodrome,
    FourMeme,
    #[serde(rename = "pancakeswap")]
    PancakeSwap,
}

impl Venue {
    pub const fn as_str(self) -> &'static str {
        match self {
            Venue::PumpFun => "pumpfun",
            Venue::PumpSwap => "pumpswap",
            Venue::RaydiumAmmV4 => "raydium_amm_v4",
            Venue::RaydiumCpmm => "raydium_cpmm",
            Venue::Jupiter => "jupiter",
            Venue::UniswapV2 => "uniswap_v2",
            Venue::UniswapV3 => "uniswap_v3",
            Venue::Aerodrome => "aerodrome",
            Venue::FourMeme => "four_meme",
            Venue::PancakeSwap => "pancakeswap",
        }
    }
}

impl Venue {
    pub const ALL: [Venue; 10] = [
        Venue::PumpFun,
        Venue::PumpSwap,
        Venue::RaydiumAmmV4,
        Venue::RaydiumCpmm,
        Venue::Jupiter,
        Venue::UniswapV2,
        Venue::UniswapV3,
        Venue::Aerodrome,
        Venue::FourMeme,
        Venue::PancakeSwap,
    ];
}

impl fmt::Display for Venue {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

/// How final the on-chain observation behind a message is.
///
/// Solana does not reorganise finalized blocks, but a `processed` observation can be
/// dropped if its fork loses. Signals are emitted at `processed` for speed and carry
/// that fact so consumers can decide how much to trust them.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize, PartialOrd, Ord)]
#[serde(rename_all = "snake_case")]
pub enum Commitment {
    Processed,
    Confirmed,
    Finalized,
}

impl Commitment {
    pub const fn as_str(self) -> &'static str {
        match self {
            Commitment::Processed => "processed",
            Commitment::Confirmed => "confirmed",
            Commitment::Finalized => "finalized",
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn wire_names_match_subject_tokens() {
        for v in Venue::ALL {
            assert_eq!(serde_json::to_value(v).unwrap(), v.as_str(), "{v:?}");
        }
        for c in [Chain::Solana, Chain::Ethereum, Chain::Base, Chain::Bsc] {
            assert_eq!(serde_json::to_value(c).unwrap(), c.as_str());
        }
        for c in [Commitment::Processed, Commitment::Confirmed, Commitment::Finalized] {
            assert_eq!(serde_json::to_value(c).unwrap(), c.as_str());
        }
    }
}
