//! Host edge socket (plan 0080 D4): signed hello, reconnect with bounded backoff.
//!
//! The host dials `<edge>/v1/host/<host_id>`, sends
//! `{"t":"hello","host_id":…,"ts":…,"sig":…}` where `sig` is Ed25519 over
//! `"sevn-v1|edge|" || host_id || ts`, then relays frames for the host's Durable Object.

use std::time::{Duration, SystemTime, UNIX_EPOCH};

use ed25519_dalek::{Signer, SigningKey};
use futures_util::{SinkExt, StreamExt};
use serde_json::{Value, json};
use thiserror::Error;
use tokio_tungstenite::connect_async;
use tokio_tungstenite::tungstenite::Message;

use sevn_link_proto::handshake::{HandshakeError, b64u_encode, host_hello_message};

#[derive(Debug, Error)]
pub enum EdgeError {
    #[error("invalid edge url: {0}")]
    InvalidUrl(String),
    #[error("edge websocket error: {0}")]
    WebSocket(String),
    #[error("handshake error: {0}")]
    Handshake(#[from] HandshakeError),
}

#[derive(Debug, Clone)]
pub struct EdgeHostConfig {
    pub edge_url: String,
    pub host_id: String,
    pub host_seed: [u8; 32],
    pub backoff_min_ms: u64,
    pub backoff_max_ms: u64,
}

impl EdgeHostConfig {
    pub fn new(
        edge_url: impl Into<String>,
        host_id: impl Into<String>,
        host_seed: [u8; 32],
    ) -> Self {
        Self {
            edge_url: edge_url.into(),
            host_id: host_id.into(),
            host_seed,
            backoff_min_ms: 500,
            backoff_max_ms: 30_000,
        }
    }
}

pub fn unix_now() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|duration| duration.as_secs() as i64)
        .unwrap_or(0)
}

/// Sign the host hello: Ed25519 over `"sevn-v1|edge|" || host_id || ts`, base64url no pad.
pub fn sign_host_hello(host_id: &str, seed: &[u8; 32], ts: i64) -> Result<String, HandshakeError> {
    if host_id.is_empty() {
        return Err(HandshakeError::InvalidEncoding);
    }
    let key = SigningKey::from_bytes(seed);
    let signature = key.sign(&host_hello_message(host_id, ts));
    Ok(b64u_encode(&signature.to_bytes()))
}

/// The host socket URL for `edge_url` (`http(s)`/`ws(s)` base) and `host_id`.
pub fn host_socket_url(edge_url: &str, host_id: &str) -> Result<String, EdgeError> {
    let trimmed = edge_url.trim().trim_end_matches('/');
    let base = if let Some(rest) = trimmed.strip_prefix("https://") {
        format!("wss://{rest}")
    } else if let Some(rest) = trimmed.strip_prefix("http://") {
        format!("ws://{rest}")
    } else if trimmed.starts_with("wss://") || trimmed.starts_with("ws://") {
        trimmed.to_owned()
    } else {
        return Err(EdgeError::InvalidUrl(trimmed.to_owned()));
    };
    Ok(format!("{base}/v1/host/{host_id}"))
}

pub struct EdgeHostClient {
    config: EdgeHostConfig,
}

impl EdgeHostClient {
    pub fn new(config: EdgeHostConfig) -> Self {
        Self { config }
    }

    /// Connect, sign hello, and relay frames until closed; reconnect forever with backoff.
    ///
    /// `on_frame` may return one JSON response to send back to the edge (for example an
    /// `accept` reply); returning `None` sends nothing. Errors that are not transport
    /// failures end the loop.
    pub async fn run<F>(&self, mut on_frame: F) -> Result<(), EdgeError>
    where
        F: FnMut(Value) -> Option<Value>,
    {
        let url = host_socket_url(&self.config.edge_url, &self.config.host_id)?;
        let mut delay = self.config.backoff_min_ms.max(1);
        loop {
            match self.session(&url, &mut on_frame).await {
                Ok(()) => {
                    delay = self.config.backoff_min_ms.max(1);
                }
                Err(EdgeError::InvalidUrl(reason)) => return Err(EdgeError::InvalidUrl(reason)),
                Err(err) => {
                    tracing::warn!(error = %err, "edge host socket closed; reconnecting");
                }
            }
            tokio::time::sleep(Duration::from_millis(delay)).await;
            delay = (delay.saturating_mul(2)).min(self.config.backoff_max_ms.max(delay));
        }
    }

    async fn session<F>(&self, url: &str, on_frame: &mut F) -> Result<(), EdgeError>
    where
        F: FnMut(Value) -> Option<Value>,
    {
        let (mut ws, _response) = connect_async(url)
            .await
            .map_err(|err| EdgeError::WebSocket(err.to_string()))?;
        let ts = unix_now();
        let hello = json!({
            "t": "hello",
            "host_id": self.config.host_id,
            "ts": ts,
            "sig": sign_host_hello(&self.config.host_id, &self.config.host_seed, ts)?,
        });
        ws.send(Message::Text(hello.to_string().into()))
            .await
            .map_err(|err| EdgeError::WebSocket(err.to_string()))?;
        while let Some(message) = ws.next().await {
            match message.map_err(|err| EdgeError::WebSocket(err.to_string()))? {
                Message::Text(text) => {
                    if let Ok(value) = serde_json::from_str::<Value>(&text)
                        && let Some(reply) = on_frame(value)
                    {
                        ws.send(Message::Text(reply.to_string().into()))
                            .await
                            .map_err(|err| EdgeError::WebSocket(err.to_string()))?;
                    }
                }
                Message::Ping(payload) => {
                    ws.send(Message::Pong(payload))
                        .await
                        .map_err(|err| EdgeError::WebSocket(err.to_string()))?;
                }
                Message::Close(_) => return Ok(()),
                _ => {}
            }
        }
        Ok(())
    }
}
