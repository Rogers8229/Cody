//! NATS subject rules, applied identically by every backend so a subject that works
//! on Redis or in memory also works on JetStream.

use crate::error::{BusError, Result};

fn check_tokens(subject: &str, allow_wildcards: bool) -> Result<()> {
    if subject.is_empty() {
        return Err(BusError::InvalidSubject(subject.into(), "empty"));
    }
    if subject.len() > 255 {
        return Err(BusError::InvalidSubject(subject.into(), "longer than 255 bytes"));
    }
    let tokens: Vec<&str> = subject.split('.').collect();
    for (i, t) in tokens.iter().enumerate() {
        if t.is_empty() {
            return Err(BusError::InvalidSubject(subject.into(), "empty token"));
        }
        if t.bytes().any(|b| b.is_ascii_whitespace() || b.is_ascii_control()) {
            return Err(BusError::InvalidSubject(subject.into(), "whitespace or control character"));
        }
        let wildcard = *t == "*" || *t == ">";
        if !wildcard && (t.contains('*') || t.contains('>')) {
            return Err(BusError::InvalidSubject(subject.into(), "wildcard inside a token"));
        }
        if wildcard && !allow_wildcards {
            return Err(BusError::InvalidSubject(subject.into(), "wildcards are not allowed when publishing"));
        }
        if *t == ">" && i != tokens.len() - 1 {
            return Err(BusError::InvalidSubject(subject.into(), "'>' must be the last token"));
        }
    }
    Ok(())
}

/// A concrete subject a message can be published to.
pub fn validate_publish(subject: &str) -> Result<()> {
    check_tokens(subject, false)
}

/// A subscription filter (may contain `*` and a trailing `>`).
pub fn validate_filter(filter: &str) -> Result<()> {
    check_tokens(filter, true)
}

/// Does `subject` match `filter`?
pub fn matches(filter: &str, subject: &str) -> bool {
    let mut f = filter.split('.');
    let mut s = subject.split('.');
    loop {
        match (f.next(), s.next()) {
            (Some(">"), Some(_)) => return true,
            (Some("*"), Some(_)) => {}
            (Some(a), Some(b)) if a == b => {}
            (None, None) => return true,
            _ => return false,
        }
    }
}

/// Can some concrete subject match both patterns? (JetStream rejects streams whose
/// subject sets overlap; we check the topology up front for every backend.)
pub fn overlaps(a: &str, b: &str) -> bool {
    let mut x = a.split('.');
    let mut y = b.split('.');
    loop {
        match (x.next(), y.next()) {
            (Some(">"), Some(_)) | (Some(_), Some(">")) => return true,
            (Some("*"), Some(_)) | (Some(_), Some("*")) => {}
            (Some(p), Some(q)) if p == q => {}
            (None, None) => return true,
            _ => return false,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn matching() {
        assert!(matches("apex.signal.>", "apex.signal.token.solana"));
        assert!(matches("apex.signal.>", "apex.signal.sentiment"));
        assert!(!matches("apex.signal.>", "apex.signal"));
        assert!(matches("apex.*.token.*", "apex.signal.token.solana"));
        assert!(!matches("apex.*.token.*", "apex.signal.token.solana.extra"));
        assert!(matches("a.b", "a.b"));
        assert!(!matches("a.b", "a.b.c"));
        assert!(!matches("a.b.c", "a.b"));
    }

    #[test]
    fn validation() {
        assert!(validate_publish("apex.signal.token.solana").is_ok());
        assert!(validate_publish("apex.signal.*").is_err());
        assert!(validate_publish("apex..x").is_err());
        assert!(validate_publish("apex. x").is_err());
        assert!(validate_publish("").is_err());
        assert!(validate_filter("apex.>").is_ok());
        assert!(validate_filter("apex.>.x").is_err());
        assert!(validate_filter("apex.a*").is_err());
    }

    #[test]
    fn overlap() {
        assert!(overlaps("apex.signal.>", "apex.signal.token.*"));
        assert!(overlaps("apex.*.x", "apex.y.*"));
        assert!(!overlaps("apex.signal.>", "apex.order.>"));
        assert!(!overlaps("a.b", "a.b.c"));
        assert!(overlaps("a.>", "a.b.c"));
        assert!(!overlaps("a.>", "a"));
    }
}
