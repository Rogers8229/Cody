//! Orders, quotes, simulation results and holdings: the vocabulary between the
//! strategist, the executor and the chain adapters.

use crate::chain::{Chain, Venue};
use crate::envelope::Message;
use crate::ids::{IdempotencyKey, OrderId};
use serde::{Deserialize, Serialize};

/// Serialise `u128` amounts as decimal strings (accepting integers too on input).
/// MessagePack has no 128-bit integers and JSON consumers lose precision above 2^53,
/// so amounts never travel as numbers.
pub mod amount {
    use serde::{de, Deserializer, Serializer};

    pub fn serialize<S: Serializer>(v: &u128, s: S) -> Result<S::Ok, S::Error> {
        s.collect_str(v)
    }

    pub fn deserialize<'de, D: Deserializer<'de>>(d: D) -> Result<u128, D::Error> {
        struct V;
        impl de::Visitor<'_> for V {
            type Value = u128;
            fn expecting(&self, f: &mut std::fmt::Formatter) -> std::fmt::Result {
                f.write_str("an unsigned integer or a decimal string")
            }
            fn visit_u64<E: de::Error>(self, v: u64) -> Result<u128, E> {
                Ok(v as u128)
            }
            fn visit_u128<E: de::Error>(self, v: u128) -> Result<u128, E> {
                Ok(v)
            }
            fn visit_i64<E: de::Error>(self, v: i64) -> Result<u128, E> {
                u128::try_from(v).map_err(|_| E::custom("negative amount"))
            }
            fn visit_str<E: de::Error>(self, v: &str) -> Result<u128, E> {
                v.parse().map_err(|_| E::custom(format!("invalid amount {v:?}")))
            }
        }
        d.deserialize_any(V)
    }

    pub mod option {
        use serde::{Deserialize, Deserializer, Serializer};

        pub fn serialize<S: Serializer>(v: &Option<u128>, s: S) -> Result<S::Ok, S::Error> {
            match v {
                Some(x) => s.collect_str(x),
                None => s.serialize_none(),
            }
        }

        pub fn deserialize<'de, D: Deserializer<'de>>(d: D) -> Result<Option<u128>, D::Error> {
            #[derive(Deserialize)]
            struct W(#[serde(with = "super")] u128);
            Ok(Option::<W>::deserialize(d)?.map(|w| w.0))
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Side {
    Buy,
    Sell,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct QuoteRequest {
    pub chain: Chain,
    pub side: Side,
    pub token: String,
    /// Buy: quote-currency base units in (lamports). Sell: token base units in.
    #[serde(with = "amount")]
    pub amount_in: u128,
    pub slippage_bps: u32,
    pub venue_hint: Option<Venue>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "type", rename_all = "snake_case")]
pub enum QuoteRoute {
    /// Priced and executed directly against one venue's program.
    Direct { venue: Venue },
    /// Routed by an aggregator (e.g. Jupiter).
    Aggregator { name: String },
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Quote {
    pub route: QuoteRoute,
    pub side: Side,
    pub token: String,
    #[serde(with = "amount")]
    pub amount_in: u128,
    /// Expected output before slippage.
    #[serde(with = "amount")]
    pub amount_out: u128,
    /// Minimum acceptable output after slippage tolerance.
    #[serde(with = "amount")]
    pub min_out: u128,
    /// Venue fees included in the quote, in quote-currency base units.
    #[serde(with = "amount")]
    pub venue_fee: u128,
    pub price_impact_bps: u32,
    pub quoted_at_ns: u64,
    /// Chain state the quote was computed from (slot / block), when known.
    pub context_slot: Option<u64>,
}

/// How the executor wants a transaction landed. Chain-specific units: Solana priority
/// fee in micro-lamports per compute unit, tips in lamports.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ExecPolicy {
    /// Percentile of recent priority fees to pay (0-100).
    pub priority_fee_percentile: u8,
    /// Hard cap on the priority fee price.
    pub max_priority_fee: u64,
    /// Floor on the priority fee price.
    #[serde(default)]
    pub min_priority_fee: u64,
    /// Block-builder tip (Jito on Solana). `None` = no tip.
    pub tip: Option<u64>,
    /// Submit as an atomic bundle (Jito / Flashbots) instead of a plain transaction.
    pub use_bundle: bool,
    /// Override the compute-unit / gas limit.
    pub compute_unit_limit: Option<u32>,
    /// Give up after this wall-clock time (Unix ms).
    pub deadline_ms: u64,
}

impl Default for ExecPolicy {
    fn default() -> Self {
        Self {
            priority_fee_percentile: 75,
            max_priority_fee: 2_000_000,
            min_priority_fee: 0,
            tip: None,
            use_bundle: false,
            compute_unit_limit: None,
            deadline_ms: u64::MAX,
        }
    }
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct OrderIntent {
    pub order_id: OrderId,
    pub chain: Chain,
    pub side: Side,
    pub token: String,
    /// Buy: quote-currency base units to spend. Sell: token base units to sell.
    #[serde(with = "amount")]
    pub amount_in: u128,
    /// Explicit minimum output; when `None` it is derived from the quote and slippage.
    #[serde(default, with = "amount::option")]
    pub min_out: Option<u128>,
    pub max_slippage_bps: u32,
    pub venue_hint: Option<Venue>,
    pub policy: ExecPolicy,
    pub strategy: String,
    /// Idempotency key of the event that caused this order.
    pub cause: IdempotencyKey,
}

impl Message for OrderIntent {
    const KIND: &'static str = "order_intent";
}

/// When a signed transaction stops being able to land.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "type", rename_all = "snake_case")]
pub enum Expiry {
    /// Solana recent-blockhash transaction: dead once the block height passes this.
    BlockHeight { last_valid: u64 },
    /// Durable-nonce transaction: lands until the nonce account advances past `nonce`.
    DurableNonce { account: String, nonce: String },
}

/// A signed, ready-to-broadcast order. `wire` holds the serialized transactions in
/// submission order (one for a plain transaction, several for a bundle).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct PreparedOrder {
    pub order_id: OrderId,
    pub chain: Chain,
    pub signatures: Vec<String>,
    #[serde(skip)]
    pub wire: Vec<Vec<u8>>,
    pub expiry: Expiry,
    pub quote: Quote,
    /// Network fee estimate in native base units (base fee + priority fee).
    pub fee_estimate: u64,
    /// Builder tip in native base units.
    pub tip: u64,
    pub use_bundle: bool,
    pub prepared_at_ns: u64,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct PathResult {
    /// e.g. `rpc:helius`, `jito:bundle`.
    pub path: String,
    pub ok: bool,
    /// Signature / bundle id on success, error text on failure.
    pub detail: String,
    pub latency_us: u64,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct BroadcastReceipt {
    pub order_id: OrderId,
    pub chain: Chain,
    pub signatures: Vec<String>,
    pub bundle_id: Option<String>,
    pub expiry: Expiry,
    pub paths: Vec<PathResult>,
    pub sent_at_ns: u64,
}

impl BroadcastReceipt {
    /// At least one path accepted the submission.
    pub fn accepted(&self) -> bool {
        self.paths.iter().any(|p| p.ok)
    }
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(tag = "state", rename_all = "snake_case")]
pub enum OrderStatus {
    /// Not seen on chain yet and still able to land.
    Pending,
    /// Included in a block. `success = false` means it landed but failed (fees paid).
    Landed { signature: String, slot: u64, success: bool, error: Option<String> },
    /// Provably can no longer land (blockhash expired / nonce advanced) and never did.
    Expired,
}

impl OrderStatus {
    pub fn is_final(&self) -> bool {
        !matches!(self, OrderStatus::Pending)
    }
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct SimOutcome {
    pub success: bool,
    pub error: Option<String>,
    pub units_consumed: Option<u64>,
    pub slot: u64,
    pub logs: Vec<String>,
}

/// Buy-then-sell in one simulated transaction: proves the token can be sold and
/// measures the full round-trip cost (venue fees, price impact, transfer taxes).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct RoundTripSim {
    pub token: String,
    pub method: String,
    #[serde(with = "amount")]
    pub quote_in: u128,
    #[serde(with = "amount")]
    pub tokens_bought: u128,
    #[serde(with = "amount")]
    pub quote_back: u128,
    /// `(quote_in - quote_back) / quote_in` in basis points.
    pub round_trip_loss_bps: u32,
    pub sell_ok: bool,
    pub error: Option<String>,
    pub units_consumed: Option<u64>,
    pub slot: u64,
}

impl RoundTripSim {
    pub fn loss_bps(quote_in: u128, quote_back: u128) -> u32 {
        if quote_in == 0 {
            return 0;
        }
        let lost = quote_in.saturating_sub(quote_back);
        ((lost.saturating_mul(10_000)) / quote_in).min(10_000) as u32
    }
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Holding {
    pub token: String,
    /// Token account address.
    pub account: String,
    #[serde(with = "amount")]
    pub amount: u128,
    pub program: String,
    pub frozen: bool,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Holdings {
    pub owner: String,
    #[serde(with = "amount")]
    pub native: u128,
    pub tokens: Vec<Holding>,
    pub slot: u64,
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn amount_accepts_numbers_and_strings() {
        #[derive(Deserialize)]
        struct A {
            #[serde(with = "amount")]
            a: u128,
            #[serde(default, with = "amount::option")]
            b: Option<u128>,
        }
        let x: A = serde_json::from_str(r#"{"a": 5, "b": "340282366920938463463374607431768211455"}"#).unwrap();
        assert_eq!(x.a, 5);
        assert_eq!(x.b, Some(u128::MAX));
        let y: A = serde_json::from_str(r#"{"a": "7"}"#).unwrap();
        assert_eq!((y.a, y.b), (7, None));
        assert!(serde_json::from_str::<A>(r#"{"a": -1}"#).is_err());
    }

    #[test]
    fn loss_bps() {
        assert_eq!(RoundTripSim::loss_bps(10_000, 9_750), 250);
        assert_eq!(RoundTripSim::loss_bps(10_000, 12_000), 0);
        assert_eq!(RoundTripSim::loss_bps(0, 0), 0);
        assert_eq!(RoundTripSim::loss_bps(100, 0), 10_000);
    }
}
