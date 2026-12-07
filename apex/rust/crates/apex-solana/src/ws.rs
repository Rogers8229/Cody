//! `logsSubscribe` over WebSocket, one task per endpoint.
//!
//! Each endpoint connection subscribes to every program, re-subscribes after
//! reconnecting, pings to keep NAT/LB state alive, and reconnects if the stream goes
//! quiet for `stale_after` (these programs log many times per second, so silence
//! means a dead connection). Backoff is exponential with jitter and resets after a
//! connection has been healthy for a while.
//!
//! Running several endpoints at once is the redundancy strategy: notifications from
//! all of them are merged and the feed keeps the first copy of each signature.
//!
//! `HTTPS_PROXY` is honoured through an HTTP CONNECT tunnel (tokio-tungstenite does
//! not do proxies itself).

use futures::{SinkExt, StreamExt};
use serde::Deserialize;
use serde_json::json;
use solana_address::Address as Pubkey;
use std::sync::Arc;
use std::time::{Duration, Instant};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::TcpStream;
use tokio::sync::mpsc;
use tokio_tungstenite::tungstenite::client::IntoClientRequest;
use tokio_tungstenite::tungstenite::protocol::WebSocketConfig;
use tokio_tungstenite::tungstenite::Message as WsMessage;
use tokio_tungstenite::{MaybeTlsStream, WebSocketStream};
use tokio_util::sync::CancellationToken;

#[derive(Debug, Clone)]
pub struct WsEndpoint {
    pub label: String,
    pub url: String,
}

#[derive(Debug, Clone)]
pub struct WsConfig {
    pub commitment: String,
    pub ping_every: Duration,
    pub stale_after: Duration,
    pub backoff_min: Duration,
    pub backoff_max: Duration,
}

impl Default for WsConfig {
    fn default() -> Self {
        Self {
            commitment: "processed".into(),
            ping_every: Duration::from_secs(15),
            stale_after: Duration::from_secs(10),
            backoff_min: Duration::from_millis(100),
            backoff_max: Duration::from_secs(5),
        }
    }
}

/// One `logsNotification`.
#[derive(Debug, Clone)]
pub struct LogsNote {
    pub endpoint: Arc<str>,
    pub slot: u64,
    pub signature: String,
    pub failed: bool,
    pub logs: Vec<String>,
    /// Local receive time, Unix ns.
    pub received_ns: u64,
}

#[derive(Deserialize)]
struct Notification {
    method: Option<String>,
    params: Option<NotificationParams>,
    id: Option<u64>,
    result: Option<serde_json::Value>,
    error: Option<serde_json::Value>,
}

#[derive(Deserialize)]
struct NotificationParams {
    result: LogsResult,
}

#[derive(Deserialize)]
struct LogsResult {
    context: Context,
    value: LogsValue,
}

#[derive(Deserialize)]
struct Context {
    slot: u64,
}

#[derive(Deserialize)]
struct LogsValue {
    signature: String,
    err: Option<serde_json::Value>,
    #[serde(default)]
    logs: Vec<String>,
}

/// Parse one text frame; `Ok(None)` for frames that are not log notifications.
pub fn parse_frame(text: &str, endpoint: &Arc<str>, received_ns: u64) -> Result<Option<LogsNote>, String> {
    let n: Notification = serde_json::from_str(text).map_err(|e| e.to_string())?;
    if let Some(err) = n.error {
        return Err(format!("subscription error: {err}"));
    }
    if n.method.as_deref() != Some("logsNotification") {
        let _ = (n.id, n.result); // subscription confirmations
        return Ok(None);
    }
    let r = n.params.ok_or("notification without params")?.result;
    Ok(Some(LogsNote {
        endpoint: endpoint.clone(),
        slot: r.context.slot,
        signature: r.value.signature,
        failed: r.value.err.is_some_and(|e| !e.is_null()),
        logs: r.value.logs,
        received_ns,
    }))
}

type Ws = WebSocketStream<MaybeTlsStream<TcpStream>>;

fn ws_config() -> WebSocketConfig {
    let mut c = WebSocketConfig::default();
    c.max_message_size = Some(16 << 20);
    c.max_frame_size = Some(16 << 20);
    c
}

/// The proxy to use for `host`, from `HTTPS_PROXY` / `NO_PROXY`.
fn proxy_for(host: &str) -> Option<(String, Option<String>)> {
    let proxy = std::env::var("HTTPS_PROXY").or_else(|_| std::env::var("https_proxy")).ok();
    let no_proxy = std::env::var("NO_PROXY").or_else(|_| std::env::var("no_proxy")).unwrap_or_default();
    select_proxy(host, proxy.as_deref(), &no_proxy)
}

/// `(host:port, basic-auth "user:pass")` of the proxy for `host`, if any.
fn select_proxy(host: &str, proxy: Option<&str>, no_proxy: &str) -> Option<(String, Option<String>)> {
    let proxy = proxy?;
    if no_proxy.split(',').map(str::trim).filter(|s| !s.is_empty()).any(|p| {
        p == "*" || host == p.trim_start_matches('.') || host.ends_with(&format!(".{}", p.trim_start_matches('.')))
    }) {
        return None;
    }
    let rest = proxy.trim_end_matches('/').split("://").last()?.to_owned();
    let (auth, hostport) = match rest.rsplit_once('@') {
        Some((a, h)) => (Some(a.to_owned()), h.to_owned()),
        None => (None, rest),
    };
    Some((hostport, auth))
}

async fn connect(url: &str) -> Result<Ws, String> {
    crate::ensure_crypto_provider();
    let request = url.into_client_request().map_err(|e| e.to_string())?;
    let host = request.uri().host().ok_or("url without host")?.to_owned();
    let port = request.uri().port_u16().unwrap_or(if request.uri().scheme_str() == Some("ws") { 80 } else { 443 });
    let stream = match proxy_for(&host) {
        Some((proxy, auth)) => {
            let mut s = TcpStream::connect(&proxy).await.map_err(|e| format!("proxy connect: {e}"))?;
            let mut req = format!("CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n");
            if let Some(a) = auth {
                use base64::Engine;
                req.push_str(&format!("Proxy-Authorization: Basic {}\r\n", base64::engine::general_purpose::STANDARD.encode(a)));
            }
            req.push_str("\r\n");
            s.write_all(req.as_bytes()).await.map_err(|e| e.to_string())?;
            let mut buf = Vec::with_capacity(512);
            let mut byte = [0u8; 1];
            while !buf.ends_with(b"\r\n\r\n") {
                if s.read(&mut byte).await.map_err(|e| e.to_string())? == 0 || buf.len() > 8192 {
                    return Err("proxy closed during CONNECT".into());
                }
                buf.push(byte[0]);
            }
            let head = String::from_utf8_lossy(&buf);
            let status = head.lines().next().unwrap_or("");
            if !status.split_whitespace().nth(1).is_some_and(|c| c == "200") {
                return Err(format!("proxy refused CONNECT: {status}"));
            }
            s
        }
        None => TcpStream::connect((host.as_str(), port)).await.map_err(|e| e.to_string())?,
    };
    stream.set_nodelay(true).ok();
    let (ws, _) = tokio_tungstenite::client_async_tls_with_config(request, stream, Some(ws_config()), None)
        .await
        .map_err(|e| e.to_string())?;
    Ok(ws)
}

/// Run one endpoint until cancelled, forwarding notifications to `tx`.
pub async fn run_endpoint(ep: WsEndpoint, programs: Vec<Pubkey>, cfg: WsConfig, tx: mpsc::Sender<LogsNote>, cancel: CancellationToken) {
    let label: Arc<str> = ep.label.clone().into();
    let mut backoff = cfg.backoff_min;
    while !cancel.is_cancelled() {
        let started = Instant::now();
        match session(&ep, &label, &programs, &cfg, &tx, &cancel).await {
            Ok(()) => return, // cancelled or receiver gone
            Err(e) => {
                metrics::counter!("apex_solana_ws_reconnects_total", "endpoint" => ep.label.clone()).increment(1);
                tracing::warn!(endpoint = %ep.label, error = %e, "websocket session ended; reconnecting");
            }
        }
        if started.elapsed() > Duration::from_secs(30) {
            backoff = cfg.backoff_min;
        }
        let jitter = Duration::from_millis(fastrand::u64(0..=backoff.as_millis() as u64 / 2 + 1));
        tokio::select! {
            _ = cancel.cancelled() => return,
            _ = tokio::time::sleep(backoff + jitter) => {}
        }
        backoff = (backoff * 2).min(cfg.backoff_max);
    }
}

async fn session(
    ep: &WsEndpoint,
    label: &Arc<str>,
    programs: &[Pubkey],
    cfg: &WsConfig,
    tx: &mpsc::Sender<LogsNote>,
    cancel: &CancellationToken,
) -> Result<(), String> {
    let mut ws = tokio::select! {
        _ = cancel.cancelled() => return Ok(()),
        r = tokio::time::timeout(Duration::from_secs(10), connect(&ep.url)) => r.map_err(|_| "connect timed out".to_string())??,
    };
    for (i, p) in programs.iter().enumerate() {
        let sub = json!({"jsonrpc": "2.0", "id": i + 1, "method": "logsSubscribe",
                         "params": [{"mentions": [p.to_string()]}, {"commitment": cfg.commitment}]});
        ws.send(WsMessage::Text(sub.to_string().into())).await.map_err(|e| e.to_string())?;
    }
    tracing::info!(endpoint = %ep.label, programs = programs.len(), "websocket subscribed");
    metrics::gauge!("apex_solana_ws_connected", "endpoint" => ep.label.clone()).set(1.0);
    let mut ping = tokio::time::interval(cfg.ping_every);
    ping.tick().await;
    let mut last_msg = Instant::now();
    let result = loop {
        tokio::select! {
            _ = cancel.cancelled() => break Ok(()),
            _ = ping.tick() => {
                if last_msg.elapsed() > cfg.stale_after {
                    break Err(format!("no data for {:?}", last_msg.elapsed()));
                }
                if let Err(e) = ws.send(WsMessage::Ping(Vec::new().into())).await {
                    break Err(e.to_string());
                }
            }
            msg = tokio::time::timeout(cfg.stale_after, ws.next()) => {
                let msg = match msg {
                    Err(_) => break Err(format!("stale: no frames for {:?}", cfg.stale_after)),
                    Ok(None) => break Err("stream closed".into()),
                    Ok(Some(Err(e))) => break Err(e.to_string()),
                    Ok(Some(Ok(m))) => m,
                };
                last_msg = Instant::now();
                match msg {
                    WsMessage::Text(t) => match parse_frame(&t, label, apex_core::time::unix_nanos()) {
                        Ok(Some(note)) => {
                            if tx.send(note).await.is_err() {
                                break Ok(());
                            }
                        }
                        Ok(None) => {}
                        Err(e) => {
                            metrics::counter!("apex_solana_ws_bad_frames_total", "endpoint" => ep.label.clone()).increment(1);
                            tracing::debug!(endpoint = %ep.label, error = %e, "unparseable frame");
                        }
                    },
                    WsMessage::Ping(p) => { let _ = ws.send(WsMessage::Pong(p)).await; }
                    WsMessage::Close(c) => break Err(format!("closed by server: {c:?}")),
                    _ => {}
                }
            }
        }
    };
    metrics::gauge!("apex_solana_ws_connected", "endpoint" => ep.label.clone()).set(0.0);
    let _ = ws.close(None).await;
    result
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_notifications_and_confirmations() {
        let label: Arc<str> = "a".into();
        let n = r#"{"jsonrpc":"2.0","method":"logsNotification","params":{"result":{"context":{"slot":42},"value":{"signature":"sig","err":null,"logs":["Program log: x"]}},"subscription":7}}"#;
        let note = parse_frame(n, &label, 5).unwrap().unwrap();
        assert_eq!((note.slot, note.signature.as_str(), note.failed, note.logs.len()), (42, "sig", false, 1));
        let failed = n.replace("\"err\":null", "\"err\":{\"InstructionError\":[0,{\"Custom\":1}]}");
        assert!(parse_frame(&failed, &label, 5).unwrap().unwrap().failed);
        assert!(parse_frame(r#"{"jsonrpc":"2.0","result":123,"id":1}"#, &label, 5).unwrap().is_none());
        assert!(parse_frame(r#"{"jsonrpc":"2.0","error":{"code":-32602},"id":1}"#, &label, 5).is_err());
    }

    #[test]
    fn real_fixture_notifications_parse() {
        let raw = std::fs::read_to_string(concat!(env!("CARGO_MANIFEST_DIR"), "/tests/fixtures/mainnet/ws_notifications.json")).unwrap();
        let all: serde_json::Value = serde_json::from_str(&raw).unwrap();
        let label: Arc<str> = "fixture".into();
        for (name, v) in all.as_object().unwrap() {
            let frame = json!({"jsonrpc": "2.0", "method": "logsNotification", "params": {"result": v, "subscription": 1}});
            let note = parse_frame(&frame.to_string(), &label, 0).unwrap().unwrap();
            assert!(!note.logs.is_empty(), "{name}");
            assert_eq!(note.failed, name == "failed_with_data", "{name}");
        }
    }

    #[test]
    fn proxy_selection() {
        let p = Some("http://user:pw@127.0.0.1:3128/");
        let np = "localhost,.internal";
        assert_eq!(select_proxy("api.mainnet-beta.solana.com", p, np), Some(("127.0.0.1:3128".into(), Some("user:pw".into()))));
        assert_eq!(select_proxy("localhost", p, np), None);
        assert_eq!(select_proxy("rpc.internal", p, np), None);
        assert_eq!(select_proxy("x.com", Some("http://10.0.0.1:8080"), ""), Some(("10.0.0.1:8080".into(), None)));
        assert_eq!(select_proxy("x.com", None, ""), None);
    }
}
