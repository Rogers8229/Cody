//! Jupiter Swap API client (quote + swap-instructions).
//!
//! "Jupiter v6" is the on-chain aggregator program; the HTTP API is versioned
//! separately (`/swap/v1`, reachable at `lite-api.jup.ag` from the build sandbox).
//! The adapter builds its own transaction from the returned instructions, so it
//! controls compute budget, priority fee, tips and the durable nonce.
//!
//! Latency: a quote round trip is tens to hundreds of milliseconds, so Jupiter is the
//! route for non-sniper flows; Pump.fun launches trade on the direct path.

use base64::Engine;
use serde_json::{json, Value};
use solana_address::Address as Pubkey;
use solana_instruction::{AccountMeta, Instruction};
use std::str::FromStr;
use std::time::Duration;

#[derive(Debug, Clone, serde::Serialize, serde::Deserialize)]
pub struct JupiterConfig {
    #[serde(default = "default_base")]
    pub base_url: String,
    #[serde(default)]
    pub api_key: Option<String>,
    #[serde(default = "default_timeout_ms")]
    pub timeout_ms: u64,
}

fn default_base() -> String {
    "https://lite-api.jup.ag/swap/v1".into()
}
fn default_timeout_ms() -> u64 {
    3_000
}

impl Default for JupiterConfig {
    fn default() -> Self {
        Self { base_url: default_base(), api_key: None, timeout_ms: default_timeout_ms() }
    }
}

#[derive(Debug, thiserror::Error, Clone)]
pub enum JupiterError {
    #[error("http: {0}")]
    Http(String),
    #[error("no route: {0}")]
    NoRoute(String),
    #[error("decode: {0}")]
    Decode(String),
}

#[derive(Debug, Clone, Default)]
pub struct QuoteOptions {
    pub only_direct_routes: bool,
    pub max_accounts: Option<u32>,
    pub restrict_intermediate_tokens: bool,
}

#[derive(Debug, Clone)]
pub struct JupiterQuote {
    pub raw: Value,
    pub in_amount: u64,
    pub out_amount: u64,
    /// Minimum out after slippage (ExactIn).
    pub other_amount_threshold: u64,
    pub price_impact_pct: f64,
    pub labels: Vec<String>,
    pub context_slot: Option<u64>,
}

#[derive(Debug, Clone)]
pub struct JupiterSwap {
    pub setup: Vec<Instruction>,
    pub swap: Instruction,
    pub cleanup: Option<Instruction>,
    pub other: Vec<Instruction>,
    pub lookup_tables: Vec<Pubkey>,
}

impl JupiterSwap {
    /// Instructions in execution order (Jupiter's own compute-budget instructions are
    /// dropped: the adapter sets its own).
    pub fn instructions(&self) -> Vec<Instruction> {
        let mut v = self.other.clone();
        v.extend(self.setup.iter().cloned());
        v.push(self.swap.clone());
        v.extend(self.cleanup.iter().cloned());
        v
    }
}

pub struct JupiterClient {
    http: reqwest::Client,
    cfg: JupiterConfig,
}

fn num(v: &Value, key: &str) -> Result<u64, JupiterError> {
    v.get(key)
        .and_then(|x| x.as_str().and_then(|s| s.parse().ok()).or_else(|| x.as_u64()))
        .ok_or_else(|| JupiterError::Decode(format!("missing {key}")))
}

pub fn parse_instruction(v: &Value) -> Result<Instruction, JupiterError> {
    let program_id = v
        .get("programId")
        .and_then(Value::as_str)
        .and_then(|s| Pubkey::from_str(s).ok())
        .ok_or_else(|| JupiterError::Decode("programId".into()))?;
    let accounts = v
        .get("accounts")
        .and_then(Value::as_array)
        .ok_or_else(|| JupiterError::Decode("accounts".into()))?
        .iter()
        .map(|a| {
            let key = a.get("pubkey").and_then(Value::as_str).and_then(|s| Pubkey::from_str(s).ok());
            let signer = a.get("isSigner").and_then(Value::as_bool);
            let writable = a.get("isWritable").and_then(Value::as_bool);
            match (key, signer, writable) {
                (Some(k), Some(s), Some(w)) => Ok(AccountMeta { pubkey: k, is_signer: s, is_writable: w }),
                _ => Err(JupiterError::Decode("account meta".into())),
            }
        })
        .collect::<Result<Vec<_>, _>>()?;
    let data = v
        .get("data")
        .and_then(Value::as_str)
        .and_then(|d| base64::engine::general_purpose::STANDARD.decode(d).ok())
        .ok_or_else(|| JupiterError::Decode("data".into()))?;
    Ok(Instruction { program_id, accounts, data })
}

impl JupiterClient {
    pub fn new(cfg: JupiterConfig) -> Result<Self, JupiterError> {
        let http = reqwest::Client::builder()
            .timeout(Duration::from_millis(cfg.timeout_ms))
            .tcp_nodelay(true)
            .build()
            .map_err(|e| JupiterError::Http(e.to_string()))?;
        Ok(Self { http, cfg })
    }

    fn req(&self, r: reqwest::RequestBuilder) -> reqwest::RequestBuilder {
        match &self.cfg.api_key {
            Some(k) => r.header("x-api-key", k),
            None => r,
        }
    }

    pub async fn quote(
        &self,
        input: &Pubkey,
        output: &Pubkey,
        amount: u64,
        slippage_bps: u32,
        opts: &QuoteOptions,
    ) -> Result<JupiterQuote, JupiterError> {
        let mut q: Vec<(&str, String)> = vec![
            ("inputMint", input.to_string()),
            ("outputMint", output.to_string()),
            ("amount", amount.to_string()),
            ("slippageBps", slippage_bps.to_string()),
            ("swapMode", "ExactIn".into()),
        ];
        if opts.only_direct_routes {
            q.push(("onlyDirectRoutes", "true".into()));
        }
        if let Some(m) = opts.max_accounts {
            q.push(("maxAccounts", m.to_string()));
        }
        if opts.restrict_intermediate_tokens {
            q.push(("restrictIntermediateTokens", "true".into()));
        }
        let resp = self
            .req(self.http.get(format!("{}/quote", self.cfg.base_url.trim_end_matches('/'))).query(&q))
            .send()
            .await
            .map_err(|e| JupiterError::Http(e.to_string()))?;
        let status = resp.status();
        let v: Value = resp.json().await.map_err(|e| JupiterError::Http(format!("{status}: {e}")))?;
        if !status.is_success() || v.get("error").is_some() {
            let msg = v.get("error").map(|e| e.to_string()).unwrap_or_else(|| status.to_string());
            return Err(JupiterError::NoRoute(msg));
        }
        Ok(JupiterQuote {
            in_amount: num(&v, "inAmount")?,
            out_amount: num(&v, "outAmount")?,
            other_amount_threshold: num(&v, "otherAmountThreshold")?,
            price_impact_pct: v.get("priceImpactPct").and_then(|p| p.as_str().and_then(|s| s.parse().ok()).or_else(|| p.as_f64())).unwrap_or(0.0),
            labels: v
                .get("routePlan")
                .and_then(Value::as_array)
                .map(|r| r.iter().filter_map(|h| h.pointer("/swapInfo/label").and_then(Value::as_str).map(str::to_owned)).collect())
                .unwrap_or_default(),
            context_slot: v.get("contextSlot").and_then(Value::as_u64),
            raw: v,
        })
    }

    pub async fn swap_instructions(&self, quote: &JupiterQuote, user: &Pubkey) -> Result<JupiterSwap, JupiterError> {
        let body = json!({
            "quoteResponse": quote.raw,
            "userPublicKey": user.to_string(),
            "wrapAndUnwrapSol": true,
            "dynamicComputeUnitLimit": false,
        });
        let resp = self
            .req(self.http.post(format!("{}/swap-instructions", self.cfg.base_url.trim_end_matches('/'))).json(&body))
            .send()
            .await
            .map_err(|e| JupiterError::Http(e.to_string()))?;
        let status = resp.status();
        let v: Value = resp.json().await.map_err(|e| JupiterError::Http(format!("{status}: {e}")))?;
        if let Some(e) = v.get("error") {
            return Err(JupiterError::NoRoute(e.to_string()));
        }
        let list = |k: &str| -> Result<Vec<Instruction>, JupiterError> {
            v.get(k).and_then(Value::as_array).map(|a| a.iter().map(parse_instruction).collect()).unwrap_or(Ok(vec![]))
        };
        Ok(JupiterSwap {
            setup: list("setupInstructions")?,
            swap: parse_instruction(v.get("swapInstruction").ok_or_else(|| JupiterError::Decode("swapInstruction".into()))?)?,
            cleanup: v.get("cleanupInstruction").filter(|c| !c.is_null()).map(parse_instruction).transpose()?,
            other: list("otherInstructions")?,
            lookup_tables: v
                .get("addressLookupTableAddresses")
                .and_then(Value::as_array)
                .map(|a| a.iter().filter_map(|k| k.as_str().and_then(|s| Pubkey::from_str(s).ok())).collect())
                .unwrap_or_default(),
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use wiremock::matchers::{method, path, query_param};
    use wiremock::{Mock, MockServer, ResponseTemplate};

    #[tokio::test]
    async fn quote_and_instructions_roundtrip() {
        let s = MockServer::start().await;
        Mock::given(method("GET"))
            .and(path("/quote"))
            .and(query_param("amount", "1000"))
            .respond_with(ResponseTemplate::new(200).set_body_json(json!({
                "inAmount": "1000", "outAmount": "990", "otherAmountThreshold": "985", "priceImpactPct": "0.0012",
                "routePlan": [{"swapInfo": {"label": "Pump.fun Amm"}}], "contextSlot": 5
            })))
            .mount(&s)
            .await;
        let ix = json!({"programId": "JUP6LkbZbjS1jKKwapdHNy74zcZ3tLUZoi5QNyVTaV4",
                        "accounts": [{"pubkey": "So11111111111111111111111111111111111111112", "isSigner": false, "isWritable": true}],
                        "data": "AQID"});
        Mock::given(method("POST"))
            .and(path("/swap-instructions"))
            .respond_with(ResponseTemplate::new(200).set_body_json(json!({
                "computeBudgetInstructions": [], "setupInstructions": [ix], "swapInstruction": ix,
                "cleanupInstruction": null, "otherInstructions": [],
                "addressLookupTableAddresses": ["So11111111111111111111111111111111111111112"]
            })))
            .mount(&s)
            .await;
        let c = JupiterClient::new(JupiterConfig { base_url: s.uri(), api_key: None, timeout_ms: 2000 }).unwrap();
        let q = c.quote(&crate::consts::WSOL_MINT, &crate::consts::USDC_MINT, 1000, 50, &QuoteOptions::default()).await.unwrap();
        assert_eq!((q.in_amount, q.out_amount, q.other_amount_threshold, q.context_slot), (1000, 990, 985, Some(5)));
        assert_eq!(q.labels, vec!["Pump.fun Amm"]);
        let sw = c.swap_instructions(&q, &crate::consts::WSOL_MINT).await.unwrap();
        assert_eq!(sw.instructions().len(), 2);
        assert_eq!(sw.swap.data, vec![1, 2, 3]);
        assert!(sw.swap.accounts[0].is_writable && sw.cleanup.is_none());
    }
}
