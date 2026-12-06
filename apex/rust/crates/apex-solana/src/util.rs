//! Small shared pieces: signature dedup set, slot clock, base64.

use base64::Engine;
use std::collections::{HashSet, VecDeque};
use std::hash::Hash;

pub fn b64(bytes: &[u8]) -> String {
    base64::engine::general_purpose::STANDARD.encode(bytes)
}

pub fn unb64(s: &str) -> Option<Vec<u8>> {
    base64::engine::general_purpose::STANDARD.decode(s).ok()
}

/// A bounded set that forgets its oldest entries first. Public RPC delivers about half
/// of all `logsSubscribe` notifications twice (docs/findings #11), and redundant
/// endpoints deliver everything once per endpoint: this drops the repeats before any
/// decoding work is done.
pub struct RecentSet<T: Eq + Hash + Clone> {
    set: HashSet<T>,
    order: VecDeque<T>,
    cap: usize,
}

impl<T: Eq + Hash + Clone> RecentSet<T> {
    pub fn new(cap: usize) -> Self {
        Self { set: HashSet::with_capacity(cap), order: VecDeque::with_capacity(cap), cap: cap.max(1) }
    }

    /// Insert; returns `false` if the value was already present (a repeat).
    pub fn insert(&mut self, v: T) -> bool {
        if self.set.contains(&v) {
            return false;
        }
        if self.order.len() == self.cap {
            if let Some(old) = self.order.pop_front() {
                self.set.remove(&old);
            }
        }
        self.order.push_back(v.clone());
        self.set.insert(v);
        true
    }

    pub fn len(&self) -> usize {
        self.order.len()
    }

    pub fn is_empty(&self) -> bool {
        self.order.is_empty()
    }
}

/// Maps slots to the local wall-clock time they were first observed, so a signal's
/// age can be measured from when its slot appeared rather than from second-resolution
/// on-chain timestamps.
pub struct SlotClock {
    ring: Vec<(u64, u64)>,
}

impl SlotClock {
    const SIZE: usize = 2048;

    pub fn new() -> Self {
        Self { ring: vec![(u64::MAX, 0); Self::SIZE] }
    }

    /// Record an observation of `slot` at `at_ms`; keeps the earliest.
    pub fn observe(&mut self, slot: u64, at_ms: u64) {
        let i = (slot as usize) % Self::SIZE;
        let e = &mut self.ring[i];
        if e.0 != slot || at_ms < e.1 {
            if e.0 != slot {
                *e = (slot, at_ms);
            } else {
                e.1 = at_ms;
            }
        }
    }

    pub fn first_seen_ms(&self, slot: u64) -> Option<u64> {
        let e = self.ring[(slot as usize) % Self::SIZE];
        (e.0 == slot).then_some(e.1)
    }

    /// Milliseconds since `slot` was first observed (0 if never observed).
    pub fn age_ms(&self, slot: u64, now_ms: u64) -> u64 {
        self.first_seen_ms(slot).map(|t| now_ms.saturating_sub(t)).unwrap_or(0)
    }
}

impl Default for SlotClock {
    fn default() -> Self {
        Self::new()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn recent_set_forgets_oldest() {
        let mut s = RecentSet::new(2);
        assert!(s.insert("a"));
        assert!(!s.insert("a"));
        assert!(s.insert("b"));
        assert!(s.insert("c")); // evicts "a"
        assert!(s.insert("a"));
        assert!(!s.insert("c"));
        assert_eq!(s.len(), 2);
    }

    #[test]
    fn slot_clock_keeps_earliest() {
        let mut c = SlotClock::new();
        c.observe(100, 5_000);
        c.observe(100, 4_990);
        c.observe(100, 5_100);
        assert_eq!(c.first_seen_ms(100), Some(4_990));
        assert_eq!(c.age_ms(100, 5_000), 10);
        c.observe(100 + SlotClock::SIZE as u64, 9_000); // overwrites the ring slot
        assert_eq!(c.first_seen_ms(100), None);
        assert_eq!(c.age_ms(100, 9_999), 0);
    }
}
