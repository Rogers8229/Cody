//! Wall-clock helpers. Envelopes carry wall-clock nanoseconds so latency can be
//! attributed across processes and languages; in-process measurements should use
//! `std::time::Instant` instead.

use std::time::{SystemTime, UNIX_EPOCH};

/// Nanoseconds since the Unix epoch.
#[inline]
pub fn unix_nanos() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_nanos() as u64)
        .unwrap_or(0)
}

/// Milliseconds since the Unix epoch.
#[inline]
pub fn unix_millis() -> u64 {
    unix_nanos() / 1_000_000
}

/// Elapsed nanoseconds since a wall-clock timestamp, saturating at zero when the
/// timestamp is in the future (clock skew between hosts).
#[inline]
pub fn nanos_since(then_ns: u64) -> u64 {
    unix_nanos().saturating_sub(then_ns)
}
