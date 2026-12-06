//! JSON-RPC client with multiple endpoints.
//!
//! * Reads are **hedged**: sent to the first endpoint, and to the next one if no
//!   answer arrives within `hedge_after`; the first success wins. A slow or failing
//!   provider costs `hedge_after`, not a timeout.
//! * Sends **fan out**: the same signed transaction goes to every endpoint at once.
//!   Resubmitting an identical signed transaction is idempotent (same signature), so
//!   fan-out can never double-execute.
//! * Every transaction read passes `maxSupportedTransactionVersion: 1`; mainnet
//!   carries v1 transactions and reads without it fail (finding #1).

use crate::util::{b64, unb64};
use futures::stream::{FuturesUnordered, StreamExt};
use serde::Deserialize;
use serde_json::{json, Value};
use solana_address::Address as Pubkey;
use solana_hash::Hash;
use std::str::FromStr;
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::{Duration, Instant};

#[derive(Debug, Clone, thiserror::Error)]
pub enum RpcError {
    #[error("http: {0}")]
    Http(String),
    #[error("rpc error {code}: {message}")]
    Rpc { code: i64, message: String, data: Option<Value> },
    #[error("decode: {0}")]
    Decode(String),
    #[error("no endpoints configured")]
    NoEndpoints,
}

impl RpcError {
    /// Rate limited or temporarily unavailable.
    pub fn is_transient(&self) -> bool {
        match self {
            RpcError::Http(_) => true,
            RpcError::Rpc { code, .. } => matches!(code, 429 | -32005 | -32004 | -32007 | -32014 | -32016),
            _ => false,
        }
    }
}

#[derive(Debug, Clone)]
pub struct RpcEndpoint {
    pub label: String,
    pub url: String,
}

#[derive(Debug, Clone)]
pub struct RpcConfig {
    pub timeout: Duration,
    pub hedge_after: Duration,
}

impl Default for RpcConfig {
    fn default() -> Self {
        Self { timeout: Duration::from_secs(8), hedge_after: Duration::from_millis(250) }
    }
}

pub struct RpcClient {
    http: reqwest::Client,
    endpoints: Vec<RpcEndpoint>,
    cfg: RpcConfig,
    next_id: AtomicU64,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct AccountData {
    pub lamports: u64,
    pub owner: Pubkey,
    pub data: Vec<u8>,
    pub executable: bool,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SigStatus {
    pub slot: u64,
    pub err: Option<Value>,
    pub confirmation: Option<String>,
}

#[derive(Debug, Clone, Default)]
pub struct SimOptions {
    pub sig_verify: bool,
    pub replace_recent_blockhash: bool,
    /// Return these accounts' post-simulation state.
    pub accounts: Vec<Pubkey>,
    pub inner_instructions: bool,
}

#[derive(Debug, Clone)]
pub struct SimResponse {
    pub slot: u64,
    pub err: Option<Value>,
    pub logs: Vec<String>,
    pub units_consumed: Option<u64>,
    pub accounts: Vec<Option<AccountData>>,
    pub pre_balances: Vec<u64>,
    pub post_balances: Vec<u64>,
    pub raw: Value,
}

#[derive(Debug, Clone)]
pub struct SendResult {
    pub endpoint: String,
    pub result: Result<String, RpcError>,
    pub latency: Duration,
}

pub fn parse_account(v: &Value) -> Option<AccountData> {
    if v.is_null() {
        return None;
    }
    let data = v.get("data")?.as_array()?.first()?.as_str()?;
    Some(AccountData {
        lamports: v.get("lamports")?.as_u64()?,
        owner: Pubkey::from_str(v.get("owner")?.as_str()?).ok()?,
        data: unb64(data)?,
        executable: v.get("executable").and_then(Value::as_bool).unwrap_or(false),
    })
}

fn slot_of(v: &Value) -> u64 {
    v.pointer("/context/slot").and_then(Value::as_u64).unwrap_or(0)
}

impl RpcClient {
    pub fn new(endpoints: Vec<RpcEndpoint>, cfg: RpcConfig) -> Result<Self, RpcError> {
        if endpoints.is_empty() {
            return Err(RpcError::NoEndpoints);
        }
        let http = reqwest::Client::builder()
            .timeout(cfg.timeout)
            .connect_timeout(Duration::from_secs(3))
            .pool_idle_timeout(Duration::from_secs(90))
            .tcp_nodelay(true)
            .build()
            .map_err(|e| RpcError::Http(e.to_string()))?;
        Ok(Self { http, endpoints, cfg, next_id: AtomicU64::new(1) })
    }

    pub fn endpoints(&self) -> &[RpcEndpoint] {
        &self.endpoints
    }

    async fn call_one(&self, ep: &RpcEndpoint, method: &str, params: &Value) -> Result<Value, RpcError> {
        let id = self.next_id.fetch_add(1, Ordering::Relaxed);
        let started = Instant::now();
        let body = json!({"jsonrpc": "2.0", "id": id, "method": method, "params": params});
        let resp = self.http.post(&ep.url).json(&body).send().await.map_err(|e| RpcError::Http(e.to_string()))?;
        let status = resp.status();
        let v: Value = resp.json().await.map_err(|e| RpcError::Http(format!("{status}: {e}")))?;
        metrics::histogram!("apex_solana_rpc_seconds", "method" => method.to_owned(), "endpoint" => ep.label.clone())
            .record(started.elapsed().as_secs_f64());
        if let Some(err) = v.get("error") {
            metrics::counter!("apex_solana_rpc_errors_total", "method" => method.to_owned(), "endpoint" => ep.label.clone())
                .increment(1);
            return Err(RpcError::Rpc {
                code: err.get("code").and_then(Value::as_i64).unwrap_or(0),
                message: err.get("message").and_then(Value::as_str).unwrap_or("").to_owned(),
                data: err.get("data").cloned(),
            });
        }
        if !status.is_success() {
            return Err(RpcError::Http(status.to_string()));
        }
        v.get("result").cloned().ok_or_else(|| RpcError::Decode("missing result".into()))
    }

    /// Hedged read: first endpoint, then the next one after `hedge_after` or on error.
    pub async fn call(&self, method: &str, params: Value) -> Result<Value, RpcError> {
        let mut inflight = FuturesUnordered::new();
        let mut next = 0usize;
        let mut last_err = RpcError::NoEndpoints;
        let launch = |i: usize| {
            let ep = &self.endpoints[i];
            let params = &params;
            async move { self.call_one(ep, method, params).await }
        };
        inflight.push(launch(next));
        next += 1;
        loop {
            let hedge = tokio::time::sleep(self.cfg.hedge_after);
            tokio::pin!(hedge);
            tokio::select! {
                res = inflight.next() => match res {
                    Some(Ok(v)) => return Ok(v),
                    Some(Err(e)) => {
                        last_err = e;
                        if next < self.endpoints.len() {
                            inflight.push(launch(next));
                            next += 1;
                        } else if inflight.is_empty() {
                            return Err(last_err);
                        }
                    }
                    None => return Err(last_err),
                },
                _ = &mut hedge, if next < self.endpoints.len() => {
                    inflight.push(launch(next));
                    next += 1;
                }
            }
        }
    }

    /// Send the same request to every endpoint at once.
    pub async fn call_all(&self, method: &str, params: Value) -> Vec<(String, Result<Value, RpcError>, Duration)> {
        let futs = self.endpoints.iter().map(|ep| {
            let params = &params;
            async move {
                let t = Instant::now();
                let r = self.call_one(ep, method, params).await;
                (ep.label.clone(), r, t.elapsed())
            }
        });
        futures::future::join_all(futs).await
    }

    pub async fn get_slot(&self, commitment: &str) -> Result<u64, RpcError> {
        let v = self.call("getSlot", json!([{"commitment": commitment}])).await?;
        v.as_u64().ok_or_else(|| RpcError::Decode("slot".into()))
    }

    pub async fn get_block_height(&self, commitment: &str) -> Result<u64, RpcError> {
        let v = self.call("getBlockHeight", json!([{"commitment": commitment}])).await?;
        v.as_u64().ok_or_else(|| RpcError::Decode("block height".into()))
    }

    /// `(blockhash, last_valid_block_height, context slot)`.
    pub async fn get_latest_blockhash(&self, commitment: &str) -> Result<(Hash, u64, u64), RpcError> {
        let v = self.call("getLatestBlockhash", json!([{"commitment": commitment}])).await?;
        let hash = v
            .pointer("/value/blockhash")
            .and_then(Value::as_str)
            .and_then(|s| Hash::from_str(s).ok())
            .ok_or_else(|| RpcError::Decode("blockhash".into()))?;
        let lvbh = v.pointer("/value/lastValidBlockHeight").and_then(Value::as_u64).unwrap_or(0);
        Ok((hash, lvbh, slot_of(&v)))
    }

    pub async fn get_balance(&self, key: &Pubkey, commitment: &str) -> Result<u64, RpcError> {
        let v = self.call("getBalance", json!([key.to_string(), {"commitment": commitment}])).await?;
        v.get("value").and_then(Value::as_u64).ok_or_else(|| RpcError::Decode("balance".into()))
    }

    pub async fn get_account(&self, key: &Pubkey, commitment: &str) -> Result<(u64, Option<AccountData>), RpcError> {
        let v = self.call("getAccountInfo", json!([key.to_string(), {"encoding": "base64", "commitment": commitment}])).await?;
        Ok((slot_of(&v), v.get("value").and_then(parse_account)))
    }

    pub async fn get_multiple_accounts(&self, keys: &[Pubkey], commitment: &str) -> Result<(u64, Vec<Option<AccountData>>), RpcError> {
        let mut out = Vec::with_capacity(keys.len());
        let mut slot = 0;
        for chunk in keys.chunks(100) {
            let ks: Vec<String> = chunk.iter().map(|k| k.to_string()).collect();
            let v = self.call("getMultipleAccounts", json!([ks, {"encoding": "base64", "commitment": commitment}])).await?;
            slot = slot.max(slot_of(&v));
            let arr = v.get("value").and_then(Value::as_array).ok_or_else(|| RpcError::Decode("accounts".into()))?;
            out.extend(arr.iter().map(parse_account));
        }
        Ok((slot, out))
    }

    pub async fn simulate(&self, tx: &[u8], opts: &SimOptions, commitment: &str) -> Result<SimResponse, RpcError> {
        let mut cfg = json!({
            "encoding": "base64",
            "commitment": commitment,
            "sigVerify": opts.sig_verify,
            "replaceRecentBlockhash": opts.replace_recent_blockhash,
            "innerInstructions": opts.inner_instructions,
        });
        if !opts.accounts.is_empty() {
            cfg["accounts"] = json!({"encoding": "base64", "addresses": opts.accounts.iter().map(|k| k.to_string()).collect::<Vec<_>>()});
        }
        let v = self.call("simulateTransaction", json!([b64(tx), cfg])).await?;
        let val = v.get("value").cloned().unwrap_or(Value::Null);
        let nums = |key: &str| -> Vec<u64> {
            val.get(key).and_then(Value::as_array).map(|a| a.iter().filter_map(Value::as_u64).collect()).unwrap_or_default()
        };
        Ok(SimResponse {
            slot: slot_of(&v),
            err: val.get("err").filter(|e| !e.is_null()).cloned(),
            logs: val
                .get("logs")
                .and_then(Value::as_array)
                .map(|a| a.iter().filter_map(|l| l.as_str().map(str::to_owned)).collect())
                .unwrap_or_default(),
            units_consumed: val.get("unitsConsumed").and_then(Value::as_u64),
            accounts: val.get("accounts").and_then(Value::as_array).map(|a| a.iter().map(parse_account).collect()).unwrap_or_default(),
            pre_balances: nums("preBalances"),
            post_balances: nums("postBalances"),
            raw: val,
        })
    }

    /// Fan the transaction out to every endpoint (`skipPreflight`, no RPC retries:
    /// rebroadcast is the caller's job, so it stays under our control).
    pub async fn send_transaction_all(&self, tx: &[u8]) -> Vec<SendResult> {
        let params = json!([b64(tx), {"encoding": "base64", "skipPreflight": true, "maxRetries": 0}]);
        self.call_all("sendTransaction", params)
            .await
            .into_iter()
            .map(|(endpoint, r, latency)| SendResult {
                endpoint,
                result: r.and_then(|v| v.as_str().map(str::to_owned).ok_or_else(|| RpcError::Decode("signature".into()))),
                latency,
            })
            .collect()
    }

    pub async fn get_signature_statuses(&self, sigs: &[String]) -> Result<Vec<Option<SigStatus>>, RpcError> {
        let mut out = Vec::with_capacity(sigs.len());
        for chunk in sigs.chunks(256) {
            let v = self.call("getSignatureStatuses", json!([chunk, {"searchTransactionHistory": false}])).await?;
            let arr = v.get("value").and_then(Value::as_array).ok_or_else(|| RpcError::Decode("statuses".into()))?;
            out.extend(arr.iter().map(|s| {
                (!s.is_null()).then(|| SigStatus {
                    slot: s.get("slot").and_then(Value::as_u64).unwrap_or(0),
                    err: s.get("err").filter(|e| !e.is_null()).cloned(),
                    confirmation: s.get("confirmationStatus").and_then(Value::as_str).map(str::to_owned),
                })
            }));
        }
        Ok(out)
    }

    /// `(slot, micro-lamports per CU)` for recent slots, for transactions that write
    /// any of `accounts`.
    pub async fn get_recent_prioritization_fees(&self, accounts: &[Pubkey]) -> Result<Vec<(u64, u64)>, RpcError> {
        let keys: Vec<String> = accounts.iter().map(|k| k.to_string()).collect();
        let v = self.call("getRecentPrioritizationFees", json!([keys])).await?;
        #[derive(Deserialize)]
        #[serde(rename_all = "camelCase")]
        struct Fee {
            slot: u64,
            prioritization_fee: u64,
        }
        let fees: Vec<Fee> = serde_json::from_value(v).map_err(|e| RpcError::Decode(e.to_string()))?;
        Ok(fees.into_iter().map(|f| (f.slot, f.prioritization_fee)).collect())
    }

    /// A confirmed transaction (encoding `json`), or `None` if not found yet.
    pub async fn get_transaction(&self, signature: &str) -> Result<Option<Value>, RpcError> {
        let v = self
            .call(
                "getTransaction",
                json!([signature, {"encoding": "json", "commitment": "confirmed", "maxSupportedTransactionVersion": 1}]),
            )
            .await?;
        Ok((!v.is_null()).then_some(v))
    }

    /// Token accounts of `owner` under `program` (raw account data).
    pub async fn get_token_accounts_by_owner(&self, owner: &Pubkey, program: &Pubkey) -> Result<(u64, Vec<(Pubkey, AccountData)>), RpcError> {
        let v = self
            .call(
                "getTokenAccountsByOwner",
                json!([owner.to_string(), {"programId": program.to_string()}, {"encoding": "base64", "commitment": "confirmed"}]),
            )
            .await?;
        let arr = v.get("value").and_then(Value::as_array).ok_or_else(|| RpcError::Decode("token accounts".into()))?;
        let mut out = Vec::with_capacity(arr.len());
        for item in arr {
            let key = item.get("pubkey").and_then(Value::as_str).and_then(|s| Pubkey::from_str(s).ok());
            let acc = item.get("account").and_then(parse_account);
            if let (Some(k), Some(a)) = (key, acc) {
                out.push((k, a));
            }
        }
        Ok((slot_of(&v), out))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use wiremock::matchers::{body_partial_json, method};
    use wiremock::{Mock, MockServer, ResponseTemplate};

    fn ok(result: Value) -> ResponseTemplate {
        ResponseTemplate::new(200).set_body_json(json!({"jsonrpc": "2.0", "id": 1, "result": result}))
    }

    #[tokio::test]
    async fn hedges_to_the_next_endpoint_when_the_first_is_slow() {
        let slow = MockServer::start().await;
        let fast = MockServer::start().await;
        Mock::given(method("POST")).respond_with(ok(json!(111)).set_delay(Duration::from_secs(3))).mount(&slow).await;
        Mock::given(method("POST")).respond_with(ok(json!(222))).mount(&fast).await;
        let c = RpcClient::new(
            vec![RpcEndpoint { label: "slow".into(), url: slow.uri() }, RpcEndpoint { label: "fast".into(), url: fast.uri() }],
            RpcConfig { timeout: Duration::from_secs(5), hedge_after: Duration::from_millis(50) },
        )
        .unwrap();
        let t = Instant::now();
        assert_eq!(c.get_slot("processed").await.unwrap(), 222);
        assert!(t.elapsed() < Duration::from_secs(1), "did not wait for the slow endpoint: {:?}", t.elapsed());
    }

    #[tokio::test]
    async fn falls_over_on_error_and_reports_rpc_errors() {
        let bad = MockServer::start().await;
        let good = MockServer::start().await;
        Mock::given(method("POST"))
            .respond_with(ResponseTemplate::new(200).set_body_json(json!({"jsonrpc":"2.0","id":1,"error":{"code":-32005,"message":"busy"}})))
            .mount(&bad)
            .await;
        Mock::given(method("POST")).and(body_partial_json(json!({"method": "getBlockHeight"}))).respond_with(ok(json!(9))).mount(&good).await;
        let c = RpcClient::new(
            vec![RpcEndpoint { label: "bad".into(), url: bad.uri() }, RpcEndpoint { label: "good".into(), url: good.uri() }],
            RpcConfig { timeout: Duration::from_secs(5), hedge_after: Duration::from_secs(10) },
        )
        .unwrap();
        assert_eq!(c.get_block_height("confirmed").await.unwrap(), 9, "errors fail over immediately");
        let only_bad = RpcClient::new(vec![RpcEndpoint { label: "bad".into(), url: bad.uri() }], RpcConfig::default()).unwrap();
        let err = only_bad.get_slot("processed").await.unwrap_err();
        assert!(matches!(err, RpcError::Rpc { code: -32005, .. }) && err.is_transient());
    }

    #[tokio::test]
    async fn fanout_sends_to_every_endpoint() {
        let a = MockServer::start().await;
        let b = MockServer::start().await;
        for s in [&a, &b] {
            Mock::given(body_partial_json(json!({"method": "sendTransaction"}))).respond_with(ok(json!("sig1"))).expect(1).mount(s).await;
        }
        let c = RpcClient::new(
            vec![RpcEndpoint { label: "a".into(), url: a.uri() }, RpcEndpoint { label: "b".into(), url: b.uri() }],
            RpcConfig::default(),
        )
        .unwrap();
        let r = c.send_transaction_all(&[1, 2, 3]).await;
        assert_eq!(r.len(), 2);
        assert!(r.iter().all(|s| matches!(&s.result, Ok(sig) if sig == "sig1")));
    }
}
