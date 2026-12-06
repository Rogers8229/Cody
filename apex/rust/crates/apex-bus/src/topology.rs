//! Stream topology, loaded from `configs/bus/topology.toml` (shared with Python).

use crate::error::{BusError, Result};
use crate::subject;
use serde::{Deserialize, Serialize};
use std::path::Path;

/// The topology shipped in the repository, embedded so a binary always has one.
pub const DEFAULT_TOPOLOGY_TOML: &str = include_str!("../../../../configs/bus/topology.toml");

#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Storage {
    #[default]
    File,
    Memory,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct StreamSpec {
    pub name: String,
    pub subjects: Vec<String>,
    /// Messages older than this are discarded. 0 = keep forever.
    #[serde(default)]
    pub max_age_secs: u64,
    /// Broker-side idempotency window. 0 = backend default (JetStream: 2 minutes).
    #[serde(default)]
    pub duplicate_window_secs: u64,
    #[serde(default)]
    pub storage: Storage,
    /// -1 = unlimited.
    #[serde(default = "unlimited")]
    pub max_bytes: i64,
    /// -1 = unlimited.
    #[serde(default = "unlimited")]
    pub max_msgs_per_subject: i64,
    #[serde(default = "one")]
    pub replicas: usize,
}

fn unlimited() -> i64 {
    -1
}
fn one() -> usize {
    1
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Topology {
    pub streams: Vec<StreamSpec>,
}

impl Topology {
    pub fn parse(toml_text: &str) -> Result<Self> {
        let t: Topology = toml::from_str(toml_text).map_err(|e| BusError::Config(format!("topology: {e}")))?;
        t.validate()?;
        Ok(t)
    }

    pub fn load(path: impl AsRef<Path>) -> Result<Self> {
        let text = std::fs::read_to_string(path.as_ref())
            .map_err(|e| BusError::Config(format!("reading {}: {e}", path.as_ref().display())))?;
        Self::parse(&text)
    }

    /// The repository topology (`configs/bus/topology.toml`).
    pub fn default_apex() -> Self {
        Self::parse(DEFAULT_TOPOLOGY_TOML).expect("embedded topology is valid")
    }

    pub fn validate(&self) -> Result<()> {
        let mut names = std::collections::HashSet::new();
        for s in &self.streams {
            if s.name.is_empty() || !s.name.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-') {
                return Err(BusError::Config(format!("invalid stream name {:?}", s.name)));
            }
            if !names.insert(&s.name) {
                return Err(BusError::Config(format!("duplicate stream {}", s.name)));
            }
            if s.subjects.is_empty() {
                return Err(BusError::Config(format!("stream {} captures no subjects", s.name)));
            }
            for p in &s.subjects {
                subject::validate_filter(p)?;
            }
            if s.max_age_secs > 0 && s.duplicate_window_secs > s.max_age_secs {
                return Err(BusError::Config(format!("stream {}: duplicate window exceeds max age", s.name)));
            }
        }
        for (i, a) in self.streams.iter().enumerate() {
            for b in &self.streams[i + 1..] {
                for pa in &a.subjects {
                    for pb in &b.subjects {
                        if subject::overlaps(pa, pb) {
                            return Err(BusError::Config(format!(
                                "streams {} ({pa}) and {} ({pb}) overlap",
                                a.name, b.name
                            )));
                        }
                    }
                }
            }
        }
        Ok(())
    }

    pub fn stream(&self, name: &str) -> Option<&StreamSpec> {
        self.streams.iter().find(|s| s.name == name)
    }

    /// The stream that captures a concrete subject.
    pub fn stream_for(&self, subject: &str) -> Option<&StreamSpec> {
        self.streams.iter().find(|s| s.subjects.iter().any(|p| subject::matches(p, subject)))
    }

    /// Return a copy with every stream and subject renamed under a prefix token, so
    /// test runs against a shared broker cannot collide with each other or with a
    /// running desk. `apex.signal.>` becomes `<prefix>.apex.signal.>`.
    pub fn namespaced(&self, prefix: &str) -> Self {
        let tag: String = prefix.chars().map(|c| if c.is_ascii_alphanumeric() { c.to_ascii_uppercase() } else { '_' }).collect();
        Self {
            streams: self
                .streams
                .iter()
                .map(|s| StreamSpec {
                    name: format!("{tag}_{}", s.name),
                    subjects: s.subjects.iter().map(|p| format!("{prefix}.{p}")).collect(),
                    ..s.clone()
                })
                .collect(),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn repository_topology_is_valid() {
        let t = Topology::default_apex();
        assert_eq!(t.stream_for("apex.signal.token.solana").unwrap().name, "APEX_SIGNALS");
        assert_eq!(t.stream_for("apex.order.intent.solana").unwrap().name, "APEX_ORDERS");
        assert_eq!(t.stream_for("apex.dlq.apex.signal.token.solana").unwrap().name, "APEX_DLQ");
        assert!(t.stream_for("nope.x").is_none());
    }

    #[test]
    fn rejects_overlap_and_bad_windows() {
        let overlap = r#"
            [[streams]]
            name = "A"
            subjects = ["x.>"]
            [[streams]]
            name = "B"
            subjects = ["x.y"]
        "#;
        assert!(Topology::parse(overlap).is_err());
        let window = r#"
            [[streams]]
            name = "A"
            subjects = ["x.>"]
            max_age_secs = 10
            duplicate_window_secs = 20
        "#;
        assert!(Topology::parse(window).is_err());
    }

    #[test]
    fn namespacing() {
        let t = Topology::default_apex().namespaced("t42");
        assert_eq!(t.stream_for("t42.apex.signal.token.solana").unwrap().name, "T42_APEX_SIGNALS");
        assert!(t.stream_for("apex.signal.token.solana").is_none());
        t.validate().unwrap();
    }
}
