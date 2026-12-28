//! Long-lived host edge socket with reconnect/backoff (plan 0080 D4, W3 host runtime).
//!
//! The bridge spawns [`run_edge_socket`] when an edge is configured. It dials the edge host
//! socket, signs the hello, forwards inbound frames to the bridge and writes outbound frames
//! (peer accept / signalling) from the bridge. On disconnect it reconnects with bounded
//! exponential backoff.

use std::time::Duration;

use futures_util::{SinkExt, StreamExt};
use serde_json::{Value, json};
use tokio::sync::mpsc;
use tokio_tungstenite::connect_async;
use tokio_tungstenite::tungstenite::Message;

use crate::config::EdgeConfig;
use crate::signal::edge::{host_socket_url, sign_host_hello, unix_now};

#[derive(Debug)]
pub enum EdgeEvent {
    Frame(Value),
    Disconnected,
}

pub async fn run_edge_socket(
    config: EdgeConfig,
    events_tx: mpsc::Sender<EdgeEvent>,
    mut out_rx: mpsc::UnboundedReceiver<Value>,
) {
    let url = match host_socket_url(&config.url, &config.host_id) {
        Ok(url) => url,
        Err(err) => {
            tracing::error!(error = %err, "invalid edge url");
            return;
        }
    };
    let mut backoff = Duration::from_millis(200);
    let max_backoff = Duration::from_secs(5);
    let mut last_ts = 0_i64;
    loop {
        let ts = unix_now().max(last_ts + 1);
        let mut authenticated = false;
        match session(
            &url,
            &config,
            &events_tx,
            &mut out_rx,
            ts,
            &mut authenticated,
        )
        .await
        {
            Ok(()) => {}
            Err(err) => {
                tracing::warn!(error = %err, "edge host socket closed; reconnecting");
            }
        }
        if authenticated {
            // Only an accepted hello advances the replay floor and resets backoff. A clean
            // close without hello.ok (for example an edge 4001 refusal) must not make the
            // reconnect loop spin at 200 ms or push ts ahead of the edge's skew window.
            last_ts = ts;
            backoff = Duration::from_millis(200);
        }
        let _ = events_tx.send(EdgeEvent::Disconnected).await;
        tokio::time::sleep(backoff).await;
        if !authenticated {
            backoff = (backoff * 2).min(max_backoff);
        }
    }
}

async fn session(
    url: &str,
    config: &EdgeConfig,
    events_tx: &mpsc::Sender<EdgeEvent>,
    out_rx: &mut mpsc::UnboundedReceiver<Value>,
    ts: i64,
    authenticated: &mut bool,
) -> Result<(), String> {
    let (mut ws, _) = connect_async(url).await.map_err(|err| err.to_string())?;
    let hello = json!({
        "t": "hello",
        "host_id": config.host_id,
        "ts": ts,
        "sig": sign_host_hello(&config.host_id, &config.host_seed, ts)
            .map_err(|err| err.to_string())?,
    });
    ws.send(Message::Text(hello.to_string().into()))
        .await
        .map_err(|err| err.to_string())?;
    trace_connected(&config.host_id);
    loop {
        tokio::select! {
            outgoing = out_rx.recv(), if *authenticated => {
                let Some(value) = outgoing else { return Ok(()); };
                ws.send(Message::Text(value.to_string().into()))
                    .await
                    .map_err(|err| err.to_string())?;
            }
            incoming = ws.next() => {
                match incoming {
                    Some(Ok(Message::Text(text))) => {
                        if let Ok(value) = serde_json::from_str::<Value>(&text) {
                            if value.get("t").and_then(Value::as_str) == Some("hello.ok") {
                                *authenticated = true;
                            }
                            if events_tx.send(EdgeEvent::Frame(value)).await.is_err() {
                                return Ok(());
                            }
                        }
                    }
                    Some(Ok(Message::Ping(payload))) => {
                        ws.send(Message::Pong(payload))
                            .await
                            .map_err(|err| err.to_string())?;
                    }
                    Some(Ok(Message::Close(_))) | None => return Ok(()),
                    Some(Ok(_)) => {}
                    Some(Err(err)) => return Err(err.to_string()),
                }
            }
        }
    }
}

fn trace_connected(host_id: &str) {
    tracing::info!(host_id = %host_id, "edge host socket connected");
}
