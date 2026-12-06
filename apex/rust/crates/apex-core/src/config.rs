//! Config loading. TOML files hold no secrets: secrets (RPC URLs with API keys,
//! keypair paths) are referenced as `${ENV_VAR}` and resolved at load time.

use serde::de::DeserializeOwned;
use std::path::Path;

#[derive(Debug, thiserror::Error)]
pub enum ConfigError {
    #[error("reading {path}: {source}")]
    Io { path: String, source: std::io::Error },
    #[error("parsing {path}: {source}")]
    Parse { path: String, source: toml::de::Error },
    #[error("{0}")]
    Env(String),
}

/// Replace `${NAME}` and `${NAME:-default}` with environment values. An unset
/// variable without a default is an error, so a missing secret fails loudly at
/// startup instead of becoming an empty string.
pub fn expand_env(input: &str) -> Result<String, ConfigError> {
    expand_with(input, |name| std::env::var(name).ok())
}

fn expand_with(input: &str, lookup: impl Fn(&str) -> Option<String>) -> Result<String, ConfigError> {
    let mut out = String::with_capacity(input.len());
    let mut rest = input;
    while let Some(start) = rest.find("${") {
        out.push_str(&rest[..start]);
        let after = &rest[start + 2..];
        let end = after
            .find('}')
            .ok_or_else(|| ConfigError::Env(format!("unterminated ${{ in config near {:?}", &rest[start..])))?;
        let expr = &after[..end];
        let (name, default) = match expr.split_once(":-") {
            Some((n, d)) => (n, Some(d)),
            None => (expr, None),
        };
        if name.is_empty() || !name.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_') {
            return Err(ConfigError::Env(format!("invalid variable name {name:?}")));
        }
        match lookup(name).or_else(|| default.map(str::to_owned)) {
            Some(v) => out.push_str(&v),
            None => return Err(ConfigError::Env(format!("environment variable {name} is not set"))),
        }
        rest = &after[end + 1..];
    }
    out.push_str(rest);
    Ok(out)
}

/// Load a TOML file into `T` after `${ENV}` expansion. Comment lines are not
/// expanded, so examples in comments never require variables to exist.
pub fn load_toml<T: DeserializeOwned>(path: impl AsRef<Path>) -> Result<T, ConfigError> {
    let path_ref = path.as_ref();
    let shown = path_ref.display().to_string();
    let raw = std::fs::read_to_string(path_ref).map_err(|source| ConfigError::Io { path: shown.clone(), source })?;
    parse_toml(&raw, &shown)
}

pub fn parse_toml<T: DeserializeOwned>(raw: &str, shown: &str) -> Result<T, ConfigError> {
    let mut expanded = String::with_capacity(raw.len());
    for line in raw.lines() {
        if line.trim_start().starts_with('#') {
            expanded.push_str(line);
        } else {
            expanded.push_str(&expand_env(line)?);
        }
        expanded.push('\n');
    }
    toml::from_str(&expanded).map_err(|source| ConfigError::Parse { path: shown.to_owned(), source })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn lookup(name: &str) -> Option<String> {
        match name {
            "A" => Some("alpha".into()),
            "EMPTY" => Some(String::new()),
            _ => None,
        }
    }

    #[test]
    fn expands_and_defaults() {
        assert_eq!(expand_with("x=${A}/y", lookup).unwrap(), "x=alpha/y");
        assert_eq!(expand_with("${MISSING:-dflt}", lookup).unwrap(), "dflt");
        assert_eq!(expand_with("${EMPTY:-dflt}", lookup).unwrap(), "");
        assert_eq!(expand_with("no vars", lookup).unwrap(), "no vars");
        assert!(expand_with("${MISSING}", lookup).is_err());
        assert!(expand_with("${A", lookup).is_err());
        assert!(expand_with("${A B}", lookup).is_err());
    }

    #[test]
    fn comments_are_not_expanded() {
        #[derive(serde::Deserialize)]
        struct C {
            a: String,
        }
        let c: C = parse_toml("# needs ${NOT_SET_ANYWHERE}\na = \"${APEX_CORE_TEST_UNSET:-ok}\"\n", "t").unwrap();
        assert_eq!(c.a, "ok");
    }
}
