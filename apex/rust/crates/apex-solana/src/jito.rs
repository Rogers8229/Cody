//! Jito block-engine client: bundles, single transactions with revert protection,
//! bundle status, tip accounts and the tip floor.
//!
//! Requests fan out to every configured block engine (regional endpoints) and are
//! paced by a local token bucket per engine: without an auth UUID Jito allows about
//! one request per second per IP, and a 429 at the wrong moment costs more than not
//! sending. NOT validated against live Jito from the build sandbox (HTTP 403 at the
//! egress proxy): exercised against a mock server only.

use crate::consts::JITO_TIP_ACCOUNTS;
use crate::util::b64;
use parking_lot::{Mutex, RwLock};
use serde_json::{json, Value};
use solana_address::Address as Pubkey;
use solana_instruction::Instruction;
use std::str::FromStr;
use std::time::{Duration, Instant};

#[derive(Debug, Clone, serde::Serialize, serde::Deserialize)]
pub struct JitoConfig {
    /// Block-engine base URLs, e.g. `https://mainnet.block-engine.jito.wtf`.
    pub block_engines: Vec<String>,
    /// Optional `x-jito-auth` UUID for higher rate limits.
    #[serde(default)]
    pub auth_uuid: Option<String>,
    #[serde(default = "default_tip_floor_url")]
    pub tip_floor_url: String,
    /// Requests per second allowed per engine.
    #[serde(default = "default_rps")]
    pub requests_per_sec: f64,
}

fn default_tip_floor_url() -> String {
    "https://bundles.jito.wtf/api/v1/bundles/tip_floor".into()
}
fn default_rps() -> f64 {
    1.0
}

#[derive(Debug, thiserror::Error, Clone)]
pub enum JitoError {
    #[error("http: {0}")]
    Http(String),
    #[error("jito error {code}: {message}")]
    Api { code: i64, message: String },
    #[error("locally rate limited")]
    RateLimited,
    #[error("decode: {0}")]
    Decode(String),
}

struct Bucket {
    tokens: f64,
    last: Instant,
}

/// Lamport tip percentiles from recently landed bundles.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct TipFloor {
    pub p25: u64,
    pub p50: u64,
    pub p75: u64,
    pub p95: u64,
    pub p99: u64,
    pub ema_p50: u64,
}

pub struct JitoClient {
    http: reqwest::Client,
    cfg: JitoConfig,
    buckets: Vec<Mutex<Bucket>>,
    tip_accounts: RwLock<Vec<Pubkey>>,
}

/// Transfer `lamports` to a Jito tip account (place it in the bundle's last
/// transaction, so the tip is only paid if everything before it succeeded).
pub fn tip_ix(payer: &Pubkey, tip_account: &Pubkey, lamports: u64) -> Instruction {
    crate::tx::transfer(payer, tip_account, lamports)
}

impl JitoClient {
    pub fn new(cfg: JitoConfig) -> Result<Self, JitoError> {
        let http = reqwest::Client::builder()
            .timeout(Duration::from_secs(5))
            .tcp_nodelay(true)
            .build()
            .map_err(|e| JitoError::Http(e.to_string()))?;
        let buckets = cfg
            .block_engines
            .iter()
            .map(|_| Mutex::new(Bucket { tokens: cfg.requests_per_sec.max(1.0), last: Instant::now() }))
            .collect();
        Ok(Self { http, cfg, buckets, tip_accounts: RwLock::new(JITO_TIP_ACCOUNTS.to_vec()) })
    }

    fn take_token(&self, i: usize) -> bool {
        let rate = self.cfg.requests_per_sec.max(0.01);
        let mut b = self.buckets[i].lock();
        let now = Instant::now();
        b.tokens = (b.tokens + now.duration_since(b.last).as_secs_f64() * rate).min(rate.max(1.0));
        b.last = now;
        if b.tokens >= 1.0 {
            b.tokens -= 1.0;
            true
        } else {
            false
        }
    }

    async fn call(&self, engine: usize, path: &str, method: &str, params: Value) -> Result<Value, JitoError> {
        if !self.take_token(engine) {
            metrics::counter!("apex_solana_jito_local_throttle_total").increment(1);
            return Err(JitoError::RateLimited);
        }
        let url = format!("{}{path}", self.cfg.block_engines[engine].trim_end_matches('/'));
        let mut req = self.http.post(&url).json(&json!({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}));
        if let Some(uuid) = &self.cfg.auth_uuid {
            req = req.header("x-jito-auth", uuid);
        }
        let resp = req.send().await.map_err(|e| JitoError::Http(e.to_string()))?;
        let status = resp.status();
        let v: Value = resp.json().await.map_err(|e| JitoError::Http(format!("{status}: {e}")))?;
        if let Some(err) = v.get("error") {
            return Err(JitoError::Api {
                code: err.get("code").and_then(Value::as_i64).unwrap_or(status.as_u16() as i64),
                message: err.get("message").and_then(Value::as_str).unwrap_or("").to_owned(),
            });
        }
        v.get("result").cloned().ok_or_else(|| JitoError::Decode(format!("{status}: no result")))
    }

    async fn fan_out(&self, path: &str, method: &str, params: Value) -> Vec<(String, Result<Value, JitoError>)> {
        let futs = (0..self.cfg.block_engines.len()).map(|i| {
            let params = params.clone();
            async move { (self.cfg.block_engines[i].clone(), self.call(i, path, method, params).await) }
        });
        futures::future::join_all(futs).await
    }

    /// Submit an atomic bundle (max 5 transactions) to every engine.
    pub async fn send_bundle(&self, txs: &[Vec<u8>]) -> Vec<(String, Result<String, JitoError>)> {
        let encoded: Vec<String> = txs.iter().map(|t| b64(t)).collect();
        self.fan_out("/api/v1/bundles", "sendBundle", json!([encoded, {"encoding": "base64"}]))
            .await
            .into_iter()
            .map(|(e, r)| (e, r.and_then(|v| v.as_str().map(str::to_owned).ok_or_else(|| JitoError::Decode("bundle id".into())))))
            .collect()
    }

    /// Submit one transaction through Jito. `bundle_only` adds revert protection: it
    /// lands only if it succeeds.
    pub async fn send_transaction(&self, tx: &[u8], bundle_only: bool) -> Vec<(String, Result<String, JitoError>)> {
        let path = if bundle_only { "/api/v1/transactions?bundleOnly=true" } else { "/api/v1/transactions" };
        self.fan_out(path, "sendTransaction", json!([b64(tx), {"encoding": "base64"}]))
            .await
            .into_iter()
            .map(|(e, r)| (e, r.and_then(|v| v.as_str().map(str::to_owned).ok_or_else(|| JitoError::Decode("signature".into())))))
            .collect()
    }

    /// `(bundle_id, status)` with status one of Invalid / Pending / Failed / Landed.
    pub async fn inflight_bundle_statuses(&self, ids: &[String]) -> Result<Vec<(String, String)>, JitoError> {
        let v = self.call(0, "/api/v1/getInflightBundleStatuses", "getInflightBundleStatuses", json!([ids])).await?;
        let arr = v.get("value").and_then(Value::as_array).ok_or_else(|| JitoError::Decode("value".into()))?;
        Ok(arr
            .iter()
            .filter_map(|s| Some((s.get("bundle_id")?.as_str()?.to_owned(), s.get("status")?.as_str()?.to_owned())))
            .collect())
    }

    pub async fn refresh_tip_accounts(&self) -> Result<usize, JitoError> {
        let v = self.call(0, "/api/v1/getTipAccounts", "getTipAccounts", json!([])).await?;
        let keys: Vec<Pubkey> =
            v.as_array().map(|a| a.iter().filter_map(|k| k.as_str().and_then(|s| Pubkey::from_str(s).ok())).collect()).unwrap_or_default();
        if keys.is_empty() {
            return Err(JitoError::Decode("no tip accounts".into()));
        }
        let n = keys.len();
        *self.tip_accounts.write() = keys;
        Ok(n)
    }

    /// A random tip account (spreads write locks across all of them).
    pub fn tip_account(&self) -> Pubkey {
        let accts = self.tip_accounts.read();
        accts[fastrand::usize(..accts.len())]
    }

    pub async fn tip_floor(&self) -> Result<TipFloor, JitoError> {
        let v: Value = self
            .http
            .get(&self.cfg.tip_floor_url)
            .send()
            .await
            .map_err(|e| JitoError::Http(e.to_string()))?
            .json()
            .await
            .map_err(|e| JitoError::Decode(e.to_string()))?;
        let row = v.as_array().and_then(|a| a.first()).ok_or_else(|| JitoError::Decode("tip floor".into()))?;
        let sol = |k: &str| row.get(k).and_then(Value::as_f64).map(|s| (s * 1e9).round() as u64).unwrap_or(0);
        Ok(TipFloor {
            p25: sol("landed_tips_25th_percentile"),
            p50: sol("landed_tips_50th_percentile"),
            p75: sol("landed_tips_75th_percentile"),
            p95: sol("landed_tips_95th_percentile"),
            p99: sol("landed_tips_99th_percentile"),
            ema_p50: sol("ema_landed_tips_50th_percentile"),
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use wiremock::matchers::{body_partial_json, header, method, path};
    use wiremock::{Mock, MockServer, ResponseTemplate};

    fn client(engines: Vec<String>, rps: f64) -> JitoClient {
        JitoClient::new(JitoConfig { block_engines: engines, auth_uuid: Some("uuid-1".into()), tip_floor_url: String::new(), requests_per_sec: rps }).unwrap()
    }

    #[tokio::test]
    async fn bundle_fans_out_with_auth_and_base64() {
        let a = MockServer::start().await;
        let b = MockServer::start().await;
        for s in [&a, &b] {
            Mock::given(method("POST"))
                .and(path("/api/v1/bundles"))
                .and(header("x-jito-auth", "uuid-1"))
                .and(body_partial_json(json!({"method": "sendBundle", "params": [["AQID"], {"encoding": "base64"}]})))
                .respond_with(ResponseTemplate::new(200).set_body_json(json!({"jsonrpc": "2.0", "id": 1, "result": "bundle-xyz"})))
                .expect(1)
                .mount(s)
                .await;
        }
        let c = client(vec![a.uri(), b.uri()], 5.0);
        let r = c.send_bundle(&[vec![1, 2, 3]]).await;
        assert!(r.iter().all(|(_, x)| matches!(x, Ok(id) if id == "bundle-xyz")), "{r:?}");
    }

    #[tokio::test]
    async fn rate_limit_is_enforced_locally() {
        let a = MockServer::start().await;
        Mock::given(method("POST"))
            .respond_with(ResponseTemplate::new(200).set_body_json(json!({"jsonrpc": "2.0", "id": 1, "result": "sig"})))
            .mount(&a)
            .await;
        let c = client(vec![a.uri()], 1.0);
        assert!(c.send_transaction(&[1], true).await[0].1.is_ok());
        assert!(matches!(c.send_transaction(&[1], true).await[0].1, Err(JitoError::RateLimited)));
    }

    #[tokio::test]
    async fn tip_accounts_and_api_errors() {
        let a = MockServer::start().await;
        Mock::given(body_partial_json(json!({"method": "getTipAccounts"})))
            .respond_with(ResponseTemplate::new(200).set_body_json(json!({"jsonrpc": "2.0", "id": 1, "result": ["96gYZGLnJYVFmbjzopPSU6QiEV5fGqZNyN9nmNhvrZU5"]})))
            .mount(&a)
            .await;
        Mock::given(body_partial_json(json!({"method": "sendBundle"})))
            .respond_with(ResponseTemplate::new(429).set_body_json(json!({"jsonrpc": "2.0", "id": 1, "error": {"code": -32097, "message": "Rate limit exceeded"}})))
            .mount(&a)
            .await;
        let c = client(vec![a.uri()], 10.0);
        assert_eq!(c.refresh_tip_accounts().await.unwrap(), 1);
        assert_eq!(c.tip_account().to_string(), "96gYZGLnJYVFmbjzopPSU6QiEV5fGqZNyN9nmNhvrZU5");
        assert!(matches!(c.send_bundle(&[vec![1]]).await[0].1, Err(JitoError::Api { code: -32097, .. })));
    }
}
