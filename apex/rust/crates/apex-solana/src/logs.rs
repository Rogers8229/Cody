//! Transaction log parsing with invoke-stack attribution.
//!
//! `logsSubscribe { mentions: [program] }` returns every transaction that merely
//! *mentions* a program, and any program can print arbitrary text. A naive parser
//! that trusts every `Program data:` line can be fed a forged Pump.fun `CreateEvent`
//! by a third-party program (a classic way to bait snipers into a fake mint).
//!
//! The runtime, not the program, writes `Program <id> invoke [n]` and
//! `Program <id> success|failed` lines, and it prefixes all program output with
//! `Program log:` / `Program data:`. A program therefore cannot fake the stack, and
//! attributing each data line to the program on top of the stack is sound.

/// One attributed log item.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum LogItem<'a> {
    /// `Program log: <text>` from `program`.
    Log { program: Option<&'a str>, depth: usize, text: &'a str },
    /// `Program data: <base64>` from `program`.
    Data { program: Option<&'a str>, depth: usize, b64: &'a str },
    /// The runtime truncated the log; later events of this transaction are missing.
    Truncated,
}

/// Iterate attributed items of a transaction's log messages.
pub fn attributed<'a, S: AsRef<str>>(logs: &'a [S]) -> impl Iterator<Item = LogItem<'a>> + 'a {
    let mut stack: Vec<&'a str> = Vec::with_capacity(8);
    logs.iter().filter_map(move |line| {
        let line = line.as_ref();
        if let Some(text) = line.strip_prefix("Program log: ") {
            return Some(LogItem::Log { program: stack.last().copied(), depth: stack.len(), text });
        }
        if let Some(b64) = line.strip_prefix("Program data: ") {
            return Some(LogItem::Data { program: stack.last().copied(), depth: stack.len(), b64 });
        }
        if line == "Log truncated" {
            return Some(LogItem::Truncated);
        }
        if let Some(rest) = line.strip_prefix("Program ") {
            let mut parts = rest.splitn(2, ' ');
            let id = parts.next().unwrap_or("");
            let tail = parts.next().unwrap_or("");
            if !is_base58_id(id) {
                return None;
            }
            if tail.starts_with("invoke [") {
                stack.push(id);
            } else if tail == "success" || tail.starts_with("failed") {
                // Pop the matching frame (the runtime always closes the top frame).
                if stack.last() == Some(&id) {
                    stack.pop();
                } else if let Some(pos) = stack.iter().rposition(|p| *p == id) {
                    stack.truncate(pos);
                }
            }
        }
        None
    })
}

fn is_base58_id(s: &str) -> bool {
    (32..=44).contains(&s.len()) && s.bytes().all(|b| b.is_ascii_alphanumeric() && !matches!(b, b'0' | b'O' | b'I' | b'l'))
}

/// Base64-decoded `Program data:` payloads emitted by `program` (exact id match).
pub fn program_data<'a, S: AsRef<str>>(logs: &'a [S], program: &'a str) -> impl Iterator<Item = Vec<u8>> + 'a {
    use base64::Engine;
    attributed(logs).filter_map(move |item| match item {
        LogItem::Data { program: Some(p), b64, .. } if p == program => {
            base64::engine::general_purpose::STANDARD.decode(b64).ok()
        }
        _ => None,
    })
}

/// True if the log was truncated by the runtime.
pub fn is_truncated<S: AsRef<str>>(logs: &[S]) -> bool {
    logs.iter().any(|l| l.as_ref() == "Log truncated")
}

#[cfg(test)]
mod tests {
    use super::*;

    const PUMP: &str = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P";
    const EVIL: &str = "EviLProgram11111111111111111111111111111111";

    #[test]
    fn attributes_by_stack_and_rejects_spoofs() {
        let logs = vec![
            format!("Program {EVIL} invoke [1]"),
            // a forged pump event printed by another program
            "Program data: G3KpTd7rY3YF".to_string(),
            format!("Program {PUMP} invoke [2]"),
            "Program log: Instruction: Buy".to_string(),
            "Program data: vdt/007mYe4=".to_string(),
            format!("Program {PUMP} consumed 1000 of 200000 compute units"),
            format!("Program {PUMP} success"),
            "Program data: AAAA".to_string(),
            format!("Program {EVIL} success"),
        ];
        let items: Vec<_> = attributed(&logs).collect();
        assert_eq!(items.len(), 4);
        assert_eq!(items[0], LogItem::Data { program: Some(EVIL), depth: 1, b64: "G3KpTd7rY3YF" });
        assert_eq!(items[1], LogItem::Log { program: Some(PUMP), depth: 2, text: "Instruction: Buy" });
        assert_eq!(items[2], LogItem::Data { program: Some(PUMP), depth: 2, b64: "vdt/007mYe4=" });
        assert_eq!(items[3], LogItem::Data { program: Some(EVIL), depth: 1, b64: "AAAA" });
        let pump_data: Vec<_> = program_data(&logs, PUMP).collect();
        assert_eq!(pump_data.len(), 1, "only the event emitted while pump was executing");
    }

    #[test]
    fn handles_failures_and_truncation() {
        let logs = vec![
            format!("Program {PUMP} invoke [1]"),
            format!("Program {PUMP} failed: custom program error: 0x1"),
            "Program log: after".to_string(),
            "Log truncated".to_string(),
        ];
        let items: Vec<_> = attributed(&logs).collect();
        assert_eq!(items[0], LogItem::Log { program: None, depth: 0, text: "after" });
        assert_eq!(items[1], LogItem::Truncated);
        assert!(is_truncated(&logs));
    }
}
