//! Unix-socket bridge between sevnd and sevn-link (plan 0065 D2).

use std::collections::HashMap;
use std::time::Duration;

use serde_json::json;
use sevn_link_proto::{
    Frame, HELLO_VERSION, ProtoError, decode_frame, encode_frame, validate_hello,
};
use tokio::io::{AsyncRead, AsyncReadExt, AsyncWrite, AsyncWriteExt};
use tokio::net::UnixStream;
use tokio::sync::mpsc;
use tracing::{debug, warn};

use crate::config::Config;
use crate::metrics::{ConnMetrics, MetricsReport};
use crate::peer::{PeerCommand, PeerEnvelope, PeerEvent};
use crate::screen::CaptureSource;

const METRICS_EVERY: Duration = Duration::from_secs(10);

#[derive(Debug, thiserror::Error)]
pub enum BridgeError {
    #[error("unix socket: {0}")]
    Io(#[from] std::io::Error),
    #[error("frame codec: {0}")]
    Proto(#[from] ProtoError),
    #[error("peer closed before hello")]
    MissingHello,
}

pub async fn write_frame<W: AsyncWrite + Unpin>(
    writer: &mut W,
    frame: &Frame,
) -> Result<(), BridgeError> {
    let bytes = encode_frame(frame)?;
    writer.write_all(&bytes).await?;
    writer.flush().await?;
    Ok(())
}

pub async fn read_frame<R: AsyncRead + Unpin>(
    reader: &mut R,
) -> Result<Option<Frame>, BridgeError> {
    let mut prefix = [0_u8; 4];
    match reader.read_exact(&mut prefix).await {
        Ok(_) => {}
        Err(err) if err.kind() == std::io::ErrorKind::UnexpectedEof => return Ok(None),
        Err(err) => return Err(BridgeError::Io(err)),
    }
    let len = u32::from_be_bytes(prefix) as usize;
    if len > sevn_link_proto::MAX_FRAME_BYTES {
        return Err(ProtoError::TooLarge {
            len,
            max: sevn_link_proto::MAX_FRAME_BYTES,
        }
        .into());
    }
    let mut body = vec![0_u8; len];
    reader.read_exact(&mut body).await?;
    let mut full = Vec::with_capacity(4 + len);
    full.extend_from_slice(&prefix);
    full.extend_from_slice(&body);
    Ok(Some(decode_frame(&full)?))
}

/// Connect to the host socket, exchange `hello`, and serve frames until disconnect.
pub async fn run(config: Config) -> Result<(), BridgeError> {
    let screen_source = config.screen_source.clone();
    let stream = UnixStream::connect(&config.sock).await?;
    let (mut reader, mut writer) = stream.into_split();
    write_frame(
        &mut writer,
        &Frame::Hello {
            version: HELLO_VERSION,
        },
    )
    .await?;
    let hello = read_frame(&mut reader)
        .await?
        .ok_or(BridgeError::MissingHello)?;
    validate_hello(&hello)?;
    debug!("hello exchanged");

    let (frame_tx, mut frame_rx) = mpsc::channel::<Frame>(64);
    let read_task = tokio::spawn(async move {
        loop {
            match read_frame(&mut reader).await {
                Ok(Some(frame)) => {
                    if frame_tx.send(frame).await.is_err() {
                        break;
                    }
                }
                Ok(None) => break,
                Err(err) => {
                    warn!(error = %err, "bridge read failed");
                    break;
                }
            }
        }
    });

    let (event_tx, mut event_rx) = mpsc::channel::<PeerEnvelope>(256);
    let mut peers: HashMap<String, mpsc::Sender<PeerCommand>> = HashMap::new();
    let mut metrics: HashMap<String, ConnMetrics> = HashMap::new();
    let mut ticker = tokio::time::interval(METRICS_EVERY);
    ticker.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
    ticker.tick().await;

    let outcome = loop {
        tokio::select! {
            frame = frame_rx.recv() => {
                let Some(frame) = frame else { break Ok(()); };
                if let Err(err) = handle_frame(frame, &mut peers, &mut metrics, &event_tx, &screen_source).await {
                    break Err(err);
                }
            }
            envelope = event_rx.recv() => {
                let Some(envelope) = envelope else { continue; };
                if let Err(err) = handle_event(envelope, &mut writer, &mut metrics).await {
                    break Err(err);
                }
            }
            _ = ticker.tick() => {
                let report = MetricsReport {
                    connections: metrics.values().cloned().collect(),
                };
                if !report.connections.is_empty()
                    && let Err(err) = write_frame(&mut writer, &Frame::Metrics { json: report.to_json() }).await
                {
                    break Err(err);
                }
            }
        }
    };
    read_task.abort();
    outcome
}

async fn handle_frame(
    frame: Frame,
    peers: &mut HashMap<String, mpsc::Sender<PeerCommand>>,
    metrics: &mut HashMap<String, ConnMetrics>,
    event_tx: &mpsc::Sender<PeerEnvelope>,
    screen_source: &CaptureSource,
) -> Result<(), BridgeError> {
    match frame {
        Frame::Signal {
            conn_id,
            json: value,
        } => {
            let kind = value
                .get("kind")
                .and_then(|item| item.as_str())
                .unwrap_or("")
                .to_owned();
            if kind == "screen" {
                let attach = value
                    .get("attach")
                    .and_then(|item| item.as_bool())
                    .unwrap_or(false);
                let request_id = value
                    .get("request_id")
                    .and_then(|item| item.as_str())
                    .map(str::to_owned);
                let delivered = if let Some(tx) = peers.get(&conn_id) {
                    tx.send(PeerCommand::Screen {
                        attach,
                        request_id: request_id.clone(),
                    })
                    .await
                    .is_ok()
                } else {
                    false
                };
                if !delivered && let Some(request_id) = request_id {
                    let _ = event_tx
                        .send(PeerEnvelope {
                            conn_id,
                            event: PeerEvent::Screen {
                                request_id,
                                error: Some((
                                    "link_unavailable".to_owned(),
                                    "the screen video link is not connected".to_owned(),
                                )),
                            },
                        })
                        .await;
                }
                return Ok(());
            }
            if let Some(tx) = peers.get(&conn_id) {
                let command = if kind == "close" {
                    PeerCommand::Close {
                        code: 1000,
                        reason: "closed".into(),
                    }
                } else {
                    PeerCommand::Signal(value)
                };
                let _ = tx.send(command).await;
                if kind == "close" {
                    peers.remove(&conn_id);
                }
                return Ok(());
            }
            if kind == "offer" {
                let (cmd_tx, cmd_rx) = mpsc::channel(64);
                peers.insert(conn_id.clone(), cmd_tx);
                metrics.insert(conn_id.clone(), conn_metrics(&conn_id));
                crate::peer::spawn(
                    conn_id,
                    value,
                    cmd_rx,
                    event_tx.clone(),
                    Some(screen_source.clone()),
                );
            }
        }
        Frame::ConnText { conn_id, text } => {
            if let Some(tx) = peers.get(&conn_id) {
                let _ = tx.send(PeerCommand::Text { text }).await;
            }
        }
        Frame::ConnBinary {
            conn_id,
            bytes,
            channel,
        } => {
            if let Some(tx) = peers.get(&conn_id) {
                let _ = tx
                    .send(PeerCommand::Binary {
                        channel: channel.unwrap_or_else(|| "files".to_owned()),
                        bytes,
                    })
                    .await;
            }
        }
        Frame::ConnClose { conn_id, .. } => {
            if let Some(tx) = peers.remove(&conn_id) {
                let _ = tx
                    .send(PeerCommand::Close {
                        code: 1000,
                        reason: "closed".into(),
                    })
                    .await;
            }
            metrics.remove(&conn_id);
        }
        Frame::ConnOpen { .. } | Frame::Metrics { .. } | Frame::Hello { .. } => {}
    }
    Ok(())
}

async fn handle_event(
    envelope: PeerEnvelope,
    writer: &mut tokio::net::unix::OwnedWriteHalf,
    metrics: &mut HashMap<String, ConnMetrics>,
) -> Result<(), BridgeError> {
    let conn_id = envelope.conn_id;
    match envelope.event {
        PeerEvent::Signal(json) => {
            write_frame(writer, &Frame::Signal { conn_id, json }).await?;
        }
        PeerEvent::Open => {
            write_frame(
                writer,
                &Frame::ConnOpen {
                    conn_id,
                    transport: "webrtc".into(),
                    device: None,
                },
            )
            .await?;
        }
        PeerEvent::Text { text } => {
            if let Some(item) = metrics.get_mut(&conn_id) {
                item.bytes_received += text.len() as u64;
            }
            write_frame(writer, &Frame::ConnText { conn_id, text }).await?;
        }
        PeerEvent::Binary { channel, bytes } => {
            if let Some(item) = metrics.get_mut(&conn_id) {
                item.bytes_received += bytes.len() as u64;
            }
            write_frame(
                writer,
                &Frame::ConnBinary {
                    conn_id,
                    bytes,
                    channel,
                },
            )
            .await?;
        }
        PeerEvent::Close { code, reason } => {
            metrics.remove(&conn_id);
            write_frame(
                writer,
                &Frame::ConnClose {
                    conn_id,
                    code,
                    reason,
                },
            )
            .await?;
        }
        PeerEvent::Sent { bytes } => {
            if let Some(item) = metrics.get_mut(&conn_id) {
                item.bytes_sent += bytes;
            }
        }
        PeerEvent::Rtt { ms } => {
            if let Some(item) = metrics.get_mut(&conn_id) {
                item.rtt_ms = Some(ms);
            }
        }
        PeerEvent::Screen { request_id, error } => {
            let mut json = json!({
                "kind": "screen",
                "request_id": request_id,
                "ok": error.is_none(),
            });
            if let Some((code, message)) = error {
                json["error"] = json!({"code": code, "message": message});
            }
            write_frame(writer, &Frame::Signal { conn_id, json }).await?;
        }
    }
    Ok(())
}

fn conn_metrics(conn_id: &str) -> ConnMetrics {
    ConnMetrics {
        conn_id: conn_id.to_owned(),
        rtt_ms: None,
        bytes_sent: 0,
        bytes_received: 0,
        candidate_type: "host".into(),
    }
}

/// One JSON line describing the sidecar's readiness.
pub fn ready_line(version: &str) -> serde_json::Value {
    json!({"event": "ready", "version": version})
}
