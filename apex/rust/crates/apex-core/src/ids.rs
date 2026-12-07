//! Identifiers.
//!
//! An [`IdempotencyKey`] names a *business event*, not a message: two processes that
//! observe the same on-chain launch must produce the same key, so the bus can drop
//! the second copy. Keys are therefore built from on-chain identity (mint, pool,
//! signature), never from timestamps or random ids.

use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::fmt;

/// Longest key sent as-is. NATS headers and Redis keys accept far more, but bounded
/// keys keep the dedup tables small; longer keys are replaced by a digest.
pub const MAX_KEY_LEN: usize = 160;

#[derive(Debug, Clone, PartialEq, Eq, Hash, Serialize, Deserialize, PartialOrd, Ord)]
#[serde(transparent)]
pub struct IdempotencyKey(String);

fn allowed(b: u8) -> bool {
    b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b'-' | b':' | b'/')
}

impl IdempotencyKey {
    /// Build a key from parts joined with `:`. Characters outside `[A-Za-z0-9._:/-]`
    /// are replaced with `_`; over-long keys are replaced by `h:<sha256 hex>`.
    pub fn from_parts(parts: &[&str]) -> Self {
        let mut s = String::with_capacity(parts.iter().map(|p| p.len() + 1).sum());
        for (i, p) in parts.iter().enumerate() {
            if i > 0 {
                s.push(':');
            }
            s.extend(p.bytes().map(|b| if allowed(b) { b as char } else { '_' }));
        }
        Self::bounded(s)
    }

    /// Accept a pre-built key, normalising it the same way as [`from_parts`].
    pub fn new(raw: impl AsRef<str>) -> Self {
        Self::from_parts(&[raw.as_ref()])
    }

    fn bounded(s: String) -> Self {
        if s.len() <= MAX_KEY_LEN && !s.is_empty() {
            Self(s)
        } else {
            let digest = Sha256::digest(s.as_bytes());
            Self(format!("h:{}", hex::encode(digest)))
        }
    }

    pub fn as_str(&self) -> &str {
        &self.0
    }
}

impl fmt::Display for IdempotencyKey {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.0)
    }
}

/// Deterministic order identifier: the same decision always yields the same id, so a
/// redelivered `OrderIntent` cannot become a second order. Stored with a UNIQUE
/// constraint in Postgres and used as the order's bus idempotency key.
#[derive(Debug, Clone, PartialEq, Eq, Hash, Serialize, Deserialize, PartialOrd, Ord)]
#[serde(transparent)]
pub struct OrderId(String);

impl OrderId {
    /// `strategy` decided `leg` (e.g. "entry", "tp1", "stop") in response to the event
    /// named by `cause` (normally the triggering signal's idempotency key).
    pub fn derive(strategy: &str, cause: &IdempotencyKey, leg: &str) -> Self {
        let mut h = Sha256::new();
        for part in [strategy.as_bytes(), cause.as_str().as_bytes(), leg.as_bytes()] {
            h.update((part.len() as u32).to_le_bytes());
            h.update(part);
        }
        Self(format!("ord_{}", &hex::encode(h.finalize())[..32]))
    }

    pub fn as_str(&self) -> &str {
        &self.0
    }

    pub fn idempotency_key(&self) -> IdempotencyKey {
        IdempotencyKey::new(&self.0)
    }
}

impl fmt::Display for OrderId {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.0)
    }
}

/// A fresh, time-ordered message id (UUIDv7). Unique per message copy; never used for
/// deduplication.
pub fn new_message_id() -> String {
    uuid::Uuid::now_v7().to_string()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn keys_are_deterministic_and_sanitised() {
        let a = IdempotencyKey::from_parts(&["solana", "pumpfun", "launch", "Mint1111"]);
        let b = IdempotencyKey::from_parts(&["solana", "pumpfun", "launch", "Mint1111"]);
        assert_eq!(a, b);
        assert_eq!(a.as_str(), "solana:pumpfun:launch:Mint1111");
        assert_eq!(IdempotencyKey::new("a b\nc").as_str(), "a_b_c");
    }

    #[test]
    fn long_keys_are_digested() {
        let long = "x".repeat(MAX_KEY_LEN + 1);
        let k = IdempotencyKey::new(&long);
        assert!(k.as_str().starts_with("h:"));
        assert_eq!(k, IdempotencyKey::new(&long));
        assert!(k.as_str().len() <= MAX_KEY_LEN);
    }

    #[test]
    fn order_ids_are_stable_and_distinct() {
        let cause = IdempotencyKey::new("solana:pumpfun:launch:Mint1");
        let a = OrderId::derive("sniper", &cause, "entry");
        assert_eq!(a, OrderId::derive("sniper", &cause, "entry"));
        assert_ne!(a, OrderId::derive("sniper", &cause, "tp1"));
        assert_ne!(a, OrderId::derive("scalp", &cause, "entry"));
        // length-prefixing prevents ("ab","c") colliding with ("a","bc")
        assert_ne!(
            OrderId::derive("ab", &IdempotencyKey::new("c"), "x"),
            OrderId::derive("a", &IdempotencyKey::new("bc"), "x")
        );
        assert!(a.as_str().starts_with("ord_") && a.as_str().len() == 36);
    }
}
