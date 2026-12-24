//! Unix-socket bridge between sevnd and sevn-link (plan 0065 D2, plan 0080 edge runtime).

use std::collections::HashMap;
use std::time::Duration;

use serde_json::{Value, json};
use sevn_link_proto::{
    Frame, HELLO_VERSION, ProtoError, decode_frame, encode_frame, validate_hello,
};
use tokio::io::{AsyncRead, AsyncReadExt, AsyncWrite, AsyncWriteExt};
use tokio::net::UnixStream;
use tokio::sync::mpsc;
use tracing::{debug, warn};

use crate::config::Config;
use crate::edge_host::{EdgeEvent, run_edge_socket};
use crate::metrics::{ConnMetrics, MetricsReport};
use crate::peer::{PeerCommand, PeerEnvelope, PeerEvent};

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

#[derive(Debug, Clone)]
struct EdgePeer {
    peer_id: String,
    device_id: String,
}

struct EdgeRouting<'a> {
    peers: &'a mut HashMap<String, mpsc::Sender<PeerCommand>>,
    metrics: &'a mut HashMap<String, ConnMetrics>,
    edge_peers: &'a mut HashMap<String, EdgePeer>,
    edge_peer_conn: &'a mut HashMap<String, String>,
    edge_devices: &'a mut HashMap<String, String>,
    event_tx: &'a mpsc::Sender<PeerEnvelope>,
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
    let (edge_out_tx, mut edge_event_rx) = match config.edge.clone() {
        Some(edge) => {
            let (events_tx, events_rx) = mpsc::channel::<EdgeEvent>(256);
            let (out_tx, out_rx) = mpsc::unbounded_channel::<Value>();
            tokio::spawn(run_edge_socket(edge, events_tx, out_rx));
            (Some(out_tx), Some(events_rx))
        }
        None => (None, None),
    };
    let mut peers: HashMap<String, mpsc::Sender<PeerCommand>> = HashMap::new();
    let mut edge_peers: HashMap<String, EdgePeer> = HashMap::new();
    let mut edge_peer_conn: HashMap<String, String> = HashMap::new();
    let mut edge_devices: HashMap<String, String> = HashMap::new();
    let mut metrics: HashMap<String, ConnMetrics> = HashMap::new();
    let mut ticker = tokio::time::interval(METRICS_EVERY);
    ticker.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
    ticker.tick().await;

    let outcome = loop {
        tokio::select! {
            frame = frame_rx.recv() => {
                let Some(frame) = frame else { break Ok(()); };
                if let Err(err) = handle_frame(frame, &mut peers, &mut metrics, &mut edge_peers, &event_tx).await {
                    break Err(err);
                }
            }
            envelope = event_rx.recv() => {
                let Some(envelope) = envelope else { continue; };
                if let Err(err) = handle_event(envelope, &mut writer, &mut metrics, &mut edge_peers, &edge_out_tx).await {
                    break Err(err);
                }
            }
            event = async {
                match edge_event_rx.as_mut() {
                    Some(rx) => rx.recv().await,
                    None => std::future::pending::<Option<EdgeEvent>>().await,
                }
            } => {
                if let Some(event) = event {
                    let mut routing = EdgeRouting {
                        peers: &mut peers,
                        metrics: &mut metrics,
                        edge_peers: &mut edge_peers,
                        edge_peer_conn: &mut edge_peer_conn,
                        edge_devices: &mut edge_devices,
                        event_tx: &event_tx,
                    };
                    if let Err(err) = handle_edge_event(event, &mut routing, &edge_out_tx).await {
                        break Err(err);
                    }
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
    edge_peers: &mut HashMap<String, EdgePeer>,
    event_tx: &mpsc::Sender<PeerEnvelope>,
) -> Result<(), BridgeError> {
    match frame {
        Frame::Signal {
            conn_id,
            json: value,
        } => {
            if edge_peers.contains_key(&conn_id) {
                return Ok(());
            }
            let kind = value
                .get("kind")
                .and_then(|item| item.as_str())
                .unwrap_or("")
                .to_owned();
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
                crate::peer::spawn(conn_id, value, cmd_rx, event_tx.clone());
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
            edge_peers.remove(&conn_id);
            metrics.remove(&conn_id);
        }
        Frame::ConnOpen { .. } | Frame::Metrics { .. } | Frame::Hello { .. } => {}
    }
    Ok(())
}

async fn handle_edge_event(
    event: EdgeEvent,
    routing: &mut EdgeRouting<'_>,
    edge_out: &Option<mpsc::UnboundedSender<Value>>,
) -> Result<(), BridgeError> {
    let peers = &mut *routing.peers;
    let metrics = &mut *routing.metrics;
    let edge_peers = &mut *routing.edge_peers;
    let edge_peer_conn = &mut *routing.edge_peer_conn;
    let edge_devices = &mut *routing.edge_devices;
    let event_tx = routing.event_tx;
    match event {
        EdgeEvent::Disconnected => {
            for conn_id in edge_peer_conn.values().cloned().collect::<Vec<_>>() {
                if let Some(tx) = peers.remove(&conn_id) {
                    let _ = tx
                        .send(PeerCommand::Close {
                            code: 1011,
                            reason: "edge disconnected".into(),
                        })
                        .await;
                }
                edge_peers.remove(&conn_id);
                metrics.remove(&conn_id);
            }
            edge_peer_conn.clear();
            edge_devices.clear();
            Ok(())
        }
        EdgeEvent::Frame(value) => {
            let kind = value.get("t").and_then(Value::as_str).unwrap_or("");
            if kind == "peer.hello" {
                let peer = value
                    .get("peer")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .to_owned();
                if peer.is_empty() {
                    return Ok(());
                }
                let device = value
                    .get("hello")
                    .and_then(|hello| hello.get("device_id"))
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .to_owned();
                edge_devices.insert(peer.clone(), device);
                if let Some(out) = edge_out {
                    let _ = out.send(json!({"t": "peer.accept", "peer": peer}));
                }
                return Ok(());
            }
            if kind == "peer.gone" {
                if let Some(peer) = value.get("peer").and_then(Value::as_str)
                    && let Some(conn_id) = edge_peer_conn.remove(peer)
                {
                    if let Some(tx) = peers.remove(&conn_id) {
                        let _ = tx
                            .send(PeerCommand::Close {
                                code: 1000,
                                reason: "peer gone".into(),
                            })
                            .await;
                    }
                    edge_peers.remove(&conn_id);
                    metrics.remove(&conn_id);
                }
                return Ok(());
            }
            if kind != "signal" {
                return Ok(());
            }
            let Some(peer) = value.get("peer").and_then(Value::as_str) else {
                return Ok(());
            };
            let Some(signal) = value.get("signal") else {
                return Ok(());
            };
            let signal_type = signal.get("type").and_then(Value::as_str).unwrap_or("");
            if signal_type == "offer" {
                let sdp = signal.get("sdp").and_then(Value::as_str).unwrap_or("");
                if peer.is_empty() || sdp.is_empty() {
                    return Ok(());
                }
                if let Some(existing) = edge_peer_conn.remove(peer) {
                    if let Some(tx) = peers.remove(&existing) {
                        let _ = tx
                            .send(PeerCommand::Close {
                                code: 1000,
                                reason: "replaced".into(),
                            })
                            .await;
                    }
                    edge_peers.remove(&existing);
                    metrics.remove(&existing);
                }
                let conn_id = format!("edge_{peer}");
                let device_id = edge_devices.get(peer).cloned().unwrap_or_default();
                let (cmd_tx, cmd_rx) = mpsc::channel(64);
                peers.insert(conn_id.clone(), cmd_tx);
                metrics.insert(conn_id.clone(), conn_metrics(&conn_id));
                edge_peers.insert(
                    conn_id.clone(),
                    EdgePeer {
                        peer_id: peer.to_owned(),
                        device_id,
                    },
                );
                edge_peer_conn.insert(peer.to_owned(), conn_id.clone());
                let offer = json!({"kind": "offer", "sdp": sdp});
                crate::peer::spawn(conn_id, offer, cmd_rx, event_tx.clone());
                return Ok(());
            }
            if signal_type == "candidate" {
                let Some(conn_id) = edge_peer_conn.get(peer).cloned() else {
                    return Ok(());
                };
                let candidate_object = signal.get("candidate");
                let line = candidate_object
                    .and_then(|candidate| candidate.get("candidate"))
                    .and_then(Value::as_str)
                    .or_else(|| signal.get("candidate").and_then(Value::as_str))
                    .unwrap_or("");
                if line.is_empty() {
                    return Ok(());
                }
                let mid = candidate_object
                    .and_then(|candidate| candidate.get("sdp_mid"))
                    .cloned()
                    .unwrap_or(Value::Null);
                let mline = candidate_object
                    .and_then(|candidate| candidate.get("sdp_mline_index"))
                    .cloned()
                    .unwrap_or(Value::Null);
                let internal = json!({
                    "kind": "candidate",
                    "candidate": line,
                    "sdp_mid": mid,
                    "sdp_mline_index": mline,
                });
                if let Some(tx) = peers.get(&conn_id) {
                    let _ = tx.send(PeerCommand::Signal(internal)).await;
                }
            }
            Ok(())
        }
    }
}

async fn handle_event(
    envelope: PeerEnvelope,
    writer: &mut tokio::net::unix::OwnedWriteHalf,
    metrics: &mut HashMap<String, ConnMetrics>,
    edge_peers: &mut HashMap<String, EdgePeer>,
    edge_out: &Option<mpsc::UnboundedSender<Value>>,
) -> Result<(), BridgeError> {
    let conn_id = envelope.conn_id;
    let edge_info = edge_peers.get(&conn_id).cloned();
    match envelope.event {
        PeerEvent::Signal(json_value) => {
            if let Some(info) = edge_info {
                if let Some(out) = edge_out {
                    let kind = json_value.get("kind").and_then(Value::as_str).unwrap_or("");
                    if kind == "answer" {
                        let sdp = json_value.get("sdp").and_then(Value::as_str).unwrap_or("");
                        let _ = out.send(json!({
                            "t": "signal",
                            "peer": info.peer_id,
                            "signal": {"type": "answer", "sdp": sdp},
                        }));
                        let candidates = json_value
                            .get("candidates")
                            .and_then(Value::as_array)
                            .cloned()
                            .unwrap_or_default();
                        for candidate in candidates {
                            if let Some(line) = candidate.as_str() {
                                let _ = out.send(json!({
                                    "t": "signal",
                                    "peer": info.peer_id,
                                    "signal": {
                                        "type": "candidate",
                                        "candidate": {
                                            "candidate": line,
                                            "sdp_mid": null,
                                            "sdp_mline_index": null,
                                        },
                                    },
                                }));
                            }
                        }
                    }
                }
                return Ok(());
            }
            write_frame(
                writer,
                &Frame::Signal {
                    conn_id,
                    json: json_value,
                },
            )
            .await?;
        }
        PeerEvent::Open { client_fp, host_fp } => {
            if let Some(info) = &edge_info {
                let (Some(client_fp), Some(host_fp)) = (client_fp, host_fp) else {
                    warn!(conn_id = %conn_id, "edge peer opened without DTLS fingerprints");
                    return Ok(());
                };
                write_frame(
                    writer,
                    &Frame::ConnOpen {
                        conn_id,
                        transport: "webrtc-edge".into(),
                        device: Some(info.device_id.clone()),
                        client_fp: Some(client_fp),
                        host_fp: Some(host_fp),
                    },
                )
                .await?;
            } else {
                write_frame(
                    writer,
                    &Frame::ConnOpen {
                        conn_id,
                        transport: "webrtc".into(),
                        device: None,
                        client_fp: None,
                        host_fp: None,
                    },
                )
                .await?;
            }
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
            edge_peers.remove(&conn_id);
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
