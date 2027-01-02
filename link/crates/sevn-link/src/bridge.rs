//! Unix-socket bridge between sevnd and sevn-link (plan 0065 D2, plan 0080 edge runtime).

use std::collections::HashMap;
use std::time::Duration;

use serde_json::{Value, json};
use sevn_link_proto::{
    Frame, HELLO_VERSION, ProtoError, decode_frame, encode_frame, validate_hello,
};
use tokio::io::{AsyncRead, AsyncReadExt, AsyncWrite, AsyncWriteExt};
use tokio::net::UnixStream;
use tokio::net::unix::OwnedWriteHalf;
use tokio::sync::mpsc;
use tracing::{debug, warn};

use crate::config::Config;
use crate::edge_host::{EdgeEvent, run_edge_socket};
use crate::metrics::{ConnMetrics, MetricsReport};
use crate::peer::{PeerCommand, PeerEnvelope, PeerEvent};
use crate::screen::CaptureSource;
use crate::turn::TurnCredentials;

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

#[derive(Debug)]
enum PendingControl {
    PeerHello { peer: String, device_id: String },
    PairHello { peer: String },
    PairLifecycle,
    Hook { edge_id: String },
    Presence { edge_id: String },
}

struct Bridge {
    writer: OwnedWriteHalf,
    event_tx: mpsc::Sender<PeerEnvelope>,
    edge_out: Option<mpsc::UnboundedSender<Value>>,
    peers: HashMap<String, mpsc::Sender<PeerCommand>>,
    metrics: HashMap<String, ConnMetrics>,
    edge_peers: HashMap<String, EdgePeer>,
    edge_peer_conn: HashMap<String, String>,
    edge_devices: HashMap<String, String>,
    edge_turn: HashMap<String, TurnCredentials>,
    pending: HashMap<String, PendingControl>,
    control_seq: u64,
    screen_source: CaptureSource,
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
    let (edge_out_tx, mut edge_event_rx) = match config.edge.clone() {
        Some(edge) => {
            let (events_tx, events_rx) = mpsc::channel::<EdgeEvent>(256);
            let (out_tx, out_rx) = mpsc::unbounded_channel::<Value>();
            tokio::spawn(run_edge_socket(edge, events_tx, out_rx));
            (Some(out_tx), Some(events_rx))
        }
        None => (None, None),
    };
    let mut bridge = Bridge {
        writer,
        event_tx,
        edge_out: edge_out_tx,
        peers: HashMap::new(),
        metrics: HashMap::new(),
        edge_peers: HashMap::new(),
        edge_peer_conn: HashMap::new(),
        edge_devices: HashMap::new(),
        edge_turn: HashMap::new(),
        pending: HashMap::new(),
        control_seq: 0,
        screen_source,
    };
    let mut ticker = tokio::time::interval(METRICS_EVERY);
    ticker.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
    ticker.tick().await;

    let outcome = loop {
        tokio::select! {
            frame = frame_rx.recv() => {
                let Some(frame) = frame else { break Ok(()); };
                if let Err(err) = bridge.handle_frame(frame).await {
                    break Err(err);
                }
            }
            envelope = event_rx.recv() => {
                let Some(envelope) = envelope else { continue; };
                if let Err(err) = bridge.handle_event(envelope).await {
                    break Err(err);
                }
            }
            event = async {
                match edge_event_rx.as_mut() {
                    Some(rx) => rx.recv().await,
                    None => std::future::pending::<Option<EdgeEvent>>().await,
                }
            } => {
                if let Some(event) = event
                    && let Err(err) = bridge.handle_edge_event(event).await
                {
                    break Err(err);
                }
            }
            _ = ticker.tick() => {
                let report = MetricsReport {
                    connections: bridge.metrics.values().cloned().collect(),
                };
                if !report.connections.is_empty()
                    && let Err(err) = bridge
                        .write(&Frame::Metrics { json: report.to_json() })
                        .await
                {
                    break Err(err);
                }
            }
        }
    };
    read_task.abort();
    outcome
}

impl Bridge {
    async fn write(&mut self, frame: &Frame) -> Result<(), BridgeError> {
        write_frame(&mut self.writer, frame).await
    }

    fn send_edge(&self, value: Value) {
        if let Some(out) = &self.edge_out {
            let _ = out.send(value);
        }
    }

    fn next_control_id(&mut self) -> String {
        self.control_seq += 1;
        format!("ctl_{}", self.control_seq)
    }

    async fn close_peer(
        &mut self,
        conn_id: &str,
        code: u16,
        reason: &str,
        notify_host: bool,
        forget_edge: bool,
        notify_edge: bool,
    ) -> Result<(), BridgeError> {
        let sender = self.peers.remove(conn_id);
        let edge = self.edge_peers.remove(conn_id);
        let active = sender.is_some() || edge.is_some();
        if notify_edge && let Some(info) = &edge {
            self.send_edge(json!({
                "t": "peer.close",
                "peer": info.peer_id,
                "code": code,
                "reason": reason,
            }));
        }
        if let Some(info) = &edge
            && forget_edge
            && self
                .edge_peer_conn
                .get(&info.peer_id)
                .is_some_and(|current| current == conn_id)
        {
            self.edge_peer_conn.remove(&info.peer_id);
            self.edge_devices.remove(&info.peer_id);
            self.edge_turn.remove(&info.peer_id);
        }
        self.metrics.remove(conn_id);
        if let Some(tx) = sender {
            let _ = tx
                .send(PeerCommand::Close {
                    code,
                    reason: reason.to_owned(),
                })
                .await;
        }
        if notify_host && active {
            self.write(&Frame::ConnClose {
                conn_id: conn_id.to_owned(),
                code,
                reason: reason.to_owned(),
            })
            .await?;
        }
        Ok(())
    }

    async fn handle_frame(&mut self, frame: Frame) -> Result<(), BridgeError> {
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
                    let delivered = if let Some(tx) = self.peers.get(&conn_id) {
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
                        // Not through `event_tx`: this task drains it, so a full queue would
                        // block the whole bridge.
                        self.handle_event(PeerEnvelope {
                            conn_id,
                            event: PeerEvent::Screen {
                                request_id,
                                error: Some((
                                    "link_unavailable".to_owned(),
                                    "the screen video link is not connected".to_owned(),
                                )),
                            },
                        })
                        .await?;
                    }
                    return Ok(());
                }
                if self.edge_peers.contains_key(&conn_id) {
                    return Ok(());
                }
                if let Some(tx) = self.peers.get(&conn_id) {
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
                        self.peers.remove(&conn_id);
                    }
                    return Ok(());
                }
                if kind == "offer" {
                    let (cmd_tx, cmd_rx) = mpsc::channel(64);
                    self.peers.insert(conn_id.clone(), cmd_tx);
                    self.metrics.insert(conn_id.clone(), conn_metrics(&conn_id));
                    crate::peer::spawn(
                        conn_id,
                        value,
                        cmd_rx,
                        self.event_tx.clone(),
                        Some(self.screen_source.clone()),
                        None,
                    );
                }
            }
            Frame::ConnText { conn_id, text } => {
                if let Some(tx) = self.peers.get(&conn_id) {
                    let _ = tx.send(PeerCommand::Text { text }).await;
                }
            }
            Frame::ConnBinary {
                conn_id,
                bytes,
                channel,
            } => {
                if let Some(tx) = self.peers.get(&conn_id) {
                    // Edge peers carry stream chunks on the ordered rpc DataChannel beside
                    // stream.open/stream.close so chunks cannot overtake either control frame.
                    let target = if self.edge_peers.contains_key(&conn_id) {
                        "rpc".to_owned()
                    } else {
                        channel.unwrap_or_else(|| "files".to_owned())
                    };
                    let _ = tx
                        .send(PeerCommand::Binary {
                            channel: target,
                            bytes,
                        })
                        .await;
                }
            }
            Frame::ConnClose {
                conn_id,
                code,
                reason,
            } => {
                self.close_peer(&conn_id, code, &reason, false, true, true)
                    .await?;
            }
            Frame::EdgeResponse { id, kind, payload } => {
                self.handle_edge_response(&id, &kind, payload).await?;
            }
            Frame::ConnOpen { .. }
            | Frame::Metrics { .. }
            | Frame::EdgeRequest { .. }
            | Frame::Hello { .. } => {}
        }
        Ok(())
    }

    async fn handle_edge_response(
        &mut self,
        id: &str,
        kind: &str,
        payload: Value,
    ) -> Result<(), BridgeError> {
        let Some(pending) = self.pending.remove(id) else {
            return Ok(());
        };
        match pending {
            PendingControl::PeerHello { peer, device_id } => {
                if kind != "peer.hello" {
                    return Ok(());
                }
                let accepted = payload.get("accept").and_then(Value::as_bool) == Some(true);
                let retry = payload.get("retry").and_then(Value::as_bool) == Some(true);
                let turn = if accepted {
                    payload
                        .get("turn")
                        .and_then(|value| TurnCredentials::from_json(value).ok())
                } else {
                    None
                };
                if let Some(turn) = turn {
                    self.edge_devices.insert(peer.clone(), device_id);
                    self.edge_turn.insert(peer.clone(), turn);
                    self.send_edge(json!({"t": "peer.accept", "peer": peer}));
                } else if retry || accepted {
                    // TURN credential fetch/parse failures are transient transport errors,
                    // not a permanent device rejection.
                    self.edge_devices.remove(&peer);
                    self.edge_turn.remove(&peer);
                    self.send_edge(json!({"t": "peer.retry", "peer": peer}));
                } else {
                    self.edge_devices.remove(&peer);
                    self.edge_turn.remove(&peer);
                    self.send_edge(json!({"t": "peer.reject", "peer": peer}));
                }
            }
            PendingControl::PairHello { peer } => {
                if kind != "pair.hello" {
                    return Ok(());
                }
                let ok = payload.get("ok").and_then(Value::as_bool) == Some(true);
                let ct = payload.get("ct").and_then(Value::as_str).unwrap_or("");
                let sig = payload.get("sig").and_then(Value::as_str).unwrap_or("");
                if ok && !ct.is_empty() && !sig.is_empty() {
                    self.send_edge(json!({
                        "t": "pair.paired",
                        "peer": peer,
                        "ct": ct,
                        "sig": sig,
                    }));
                } else {
                    self.send_edge(json!({"t": "pair.reject", "peer": peer}));
                }
            }
            PendingControl::PairLifecycle => {}
            PendingControl::Hook { edge_id } => {
                if kind != "hook" {
                    return Ok(());
                }
                let status = payload
                    .get("status")
                    .and_then(Value::as_u64)
                    .and_then(|value| u16::try_from(value).ok())
                    .filter(|value| (100..=599).contains(value))
                    .unwrap_or(502);
                let body = payload.get("body").and_then(Value::as_str).unwrap_or("");
                self.send_edge(json!({
                    "t": "hook.response",
                    "id": edge_id,
                    "status": status,
                    "body": body,
                }));
            }
            PendingControl::Presence { edge_id } => {
                if kind != "presence.query" {
                    return Ok(());
                }
                let online = payload.get("online").and_then(Value::as_bool) == Some(true);
                self.send_edge(json!({
                    "t": "presence.result",
                    "id": edge_id,
                    "online": online,
                }));
            }
        }
        Ok(())
    }

    async fn handle_edge_event(&mut self, event: EdgeEvent) -> Result<(), BridgeError> {
        match event {
            EdgeEvent::Disconnected => {
                let connections: Vec<String> = self.edge_peers.keys().cloned().collect();
                for conn_id in connections {
                    self.close_peer(&conn_id, 1011, "edge disconnected", true, true, false)
                        .await?;
                }
                self.edge_peer_conn.clear();
                self.edge_devices.clear();
                self.edge_turn.clear();
                self.pending.clear();
            }
            EdgeEvent::Frame(value) => {
                let kind = value.get("t").and_then(Value::as_str).unwrap_or("");
                match kind {
                    "peer.hello" => {
                        let peer = value
                            .get("peer")
                            .and_then(Value::as_str)
                            .unwrap_or("")
                            .to_owned();
                        if peer.is_empty() {
                            return Ok(());
                        }
                        let hello = value.get("hello").cloned().unwrap_or(Value::Null);
                        let device_id = hello
                            .get("device_id")
                            .and_then(Value::as_str)
                            .unwrap_or("")
                            .to_owned();
                        let id = self.next_control_id();
                        self.pending.insert(
                            id.clone(),
                            PendingControl::PeerHello {
                                peer: peer.clone(),
                                device_id,
                            },
                        );
                        self.write(&Frame::EdgeRequest {
                            id,
                            kind: "peer.hello".into(),
                            payload: json!({"peer": peer, "hello": hello}),
                        })
                        .await?;
                    }
                    "pair.hello" => {
                        let peer = value
                            .get("peer")
                            .and_then(Value::as_str)
                            .unwrap_or("")
                            .to_owned();
                        if peer.is_empty() {
                            return Ok(());
                        }
                        let hello = value.get("hello").cloned().unwrap_or(Value::Null);
                        let id = self.next_control_id();
                        self.pending
                            .insert(id.clone(), PendingControl::PairHello { peer: peer.clone() });
                        self.write(&Frame::EdgeRequest {
                            id,
                            kind: "pair.hello".into(),
                            payload: json!({"peer": peer, "hello": hello}),
                        })
                        .await?;
                    }
                    "pair.delivered" | "pair.cancel" => {
                        let Some(peer) = value.get("peer").and_then(Value::as_str) else {
                            return Ok(());
                        };
                        if peer.is_empty() {
                            return Ok(());
                        }
                        let id = self.next_control_id();
                        self.pending
                            .insert(id.clone(), PendingControl::PairLifecycle);
                        self.write(&Frame::EdgeRequest {
                            id,
                            kind: kind.to_owned(),
                            payload: json!({"peer": peer}),
                        })
                        .await?;
                    }
                    "peer.gone" => {
                        let Some(peer) = value.get("peer").and_then(Value::as_str) else {
                            return Ok(());
                        };
                        if let Some(conn_id) = self.edge_peer_conn.get(peer).cloned() {
                            self.close_peer(&conn_id, 1000, "peer gone", true, true, false)
                                .await?;
                        }
                        self.edge_peer_conn.remove(peer);
                        self.edge_devices.remove(peer);
                        self.edge_turn.remove(peer);
                        self.pending.retain(|_, pending| {
                            !matches!(
                                pending,
                                PendingControl::PeerHello { peer: pending_peer, .. }
                                    if pending_peer == peer
                            )
                        });
                    }
                    "hook" => {
                        let Some(edge_id) = value.get("id").and_then(Value::as_str) else {
                            return Ok(());
                        };
                        if edge_id.is_empty() {
                            return Ok(());
                        }
                        let id = self.next_control_id();
                        self.pending.insert(
                            id.clone(),
                            PendingControl::Hook {
                                edge_id: edge_id.to_owned(),
                            },
                        );
                        let payload = json!({
                            "route_id": value.get("route_id").cloned().unwrap_or(Value::Null),
                            "headers": value.get("headers").cloned().unwrap_or(json!({})),
                            "body": value.get("body").cloned().unwrap_or(Value::Null),
                        });
                        self.write(&Frame::EdgeRequest {
                            id,
                            kind: "hook".into(),
                            payload,
                        })
                        .await?;
                    }
                    "presence.query" => {
                        let Some(edge_id) = value.get("id").and_then(Value::as_str) else {
                            return Ok(());
                        };
                        if edge_id.is_empty() {
                            return Ok(());
                        }
                        let id = self.next_control_id();
                        self.pending.insert(
                            id.clone(),
                            PendingControl::Presence {
                                edge_id: edge_id.to_owned(),
                            },
                        );
                        let payload = json!({
                            "device_id": value.get("device_id").cloned().unwrap_or(Value::Null),
                            "ts": value.get("ts").cloned().unwrap_or(Value::Null),
                            "nonce": value.get("nonce").cloned().unwrap_or(Value::Null),
                            "sig": value.get("sig").cloned().unwrap_or(Value::Null),
                        });
                        self.write(&Frame::EdgeRequest {
                            id,
                            kind: "presence.query".into(),
                            payload,
                        })
                        .await?;
                    }
                    "signal" => {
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
                            let Some(device_id) = self.edge_devices.get(peer).cloned() else {
                                return Ok(());
                            };
                            let Some(turn) = self.edge_turn.get(peer).cloned() else {
                                return Ok(());
                            };
                            if let Some(existing) = self.edge_peer_conn.get(peer).cloned() {
                                self.close_peer(&existing, 1000, "replaced", true, false, false)
                                    .await?;
                                self.edge_peer_conn.remove(peer);
                            }
                            let conn_id = format!("edge_{peer}_{}", self.next_control_id());
                            let (cmd_tx, cmd_rx) = mpsc::channel(64);
                            self.peers.insert(conn_id.clone(), cmd_tx);
                            self.metrics.insert(conn_id.clone(), conn_metrics(&conn_id));
                            self.edge_peers.insert(
                                conn_id.clone(),
                                EdgePeer {
                                    peer_id: peer.to_owned(),
                                    device_id,
                                },
                            );
                            self.edge_peer_conn.insert(peer.to_owned(), conn_id.clone());
                            let offer = json!({"kind": "offer", "sdp": sdp});
                            crate::peer::spawn(
                                conn_id,
                                offer,
                                cmd_rx,
                                self.event_tx.clone(),
                                Some(self.screen_source.clone()),
                                Some(turn),
                            );
                        } else if signal_type == "candidate" {
                            let Some(conn_id) = self.edge_peer_conn.get(peer).cloned() else {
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
                            if let Some(tx) = self.peers.get(&conn_id) {
                                let _ = tx.send(PeerCommand::Signal(internal)).await;
                            }
                        }
                    }
                    _ => {}
                }
            }
        }
        Ok(())
    }

    async fn handle_event(&mut self, envelope: PeerEnvelope) -> Result<(), BridgeError> {
        let conn_id = envelope.conn_id;
        let edge_info = self.edge_peers.get(&conn_id).cloned();
        match envelope.event {
            PeerEvent::Signal(json_value) => {
                if let Some(info) = edge_info {
                    let kind = json_value.get("kind").and_then(Value::as_str).unwrap_or("");
                    if kind == "answer" {
                        let sdp = json_value.get("sdp").and_then(Value::as_str).unwrap_or("");
                        self.send_edge(json!({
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
                                self.send_edge(json!({
                                    "t": "signal",
                                    "peer": info.peer_id,
                                    "signal": {
                                        "type": "candidate",
                                        "candidate": {
                                            "candidate": line,
                                            // Edge peers use a single data-channel section; browsers
                                            // reject candidates with both ICE identifiers null.
                                            "sdp_mid": "0",
                                            "sdp_mline_index": 0,
                                        },
                                    },
                                }));
                            }
                        }
                    }
                    return Ok(());
                }
                self.write(&Frame::Signal {
                    conn_id,
                    json: json_value,
                })
                .await?;
            }
            PeerEvent::Open { client_fp, host_fp } => {
                if let Some(info) = &edge_info {
                    let (Some(client_fp), Some(host_fp)) = (client_fp, host_fp) else {
                        warn!(conn_id = %conn_id, "edge peer opened without DTLS fingerprints");
                        return Ok(());
                    };
                    self.write(&Frame::ConnOpen {
                        conn_id,
                        transport: "webrtc-edge".into(),
                        device: Some(info.device_id.clone()),
                        client_fp: Some(client_fp),
                        host_fp: Some(host_fp),
                    })
                    .await?;
                } else {
                    self.write(&Frame::ConnOpen {
                        conn_id,
                        transport: "webrtc".into(),
                        device: None,
                        client_fp: None,
                        host_fp: None,
                    })
                    .await?;
                }
            }
            PeerEvent::Text { text } => {
                if let Some(item) = self.metrics.get_mut(&conn_id) {
                    item.bytes_received += text.len() as u64;
                }
                self.write(&Frame::ConnText { conn_id, text }).await?;
            }
            PeerEvent::Binary { channel, bytes } => {
                if let Some(item) = self.metrics.get_mut(&conn_id) {
                    item.bytes_received += bytes.len() as u64;
                }
                self.write(&Frame::ConnBinary {
                    conn_id,
                    bytes,
                    channel,
                })
                .await?;
            }
            PeerEvent::Close { code, reason } => {
                self.close_peer(&conn_id, code, &reason, true, true, true)
                    .await?;
            }
            PeerEvent::Sent { bytes } => {
                if let Some(item) = self.metrics.get_mut(&conn_id) {
                    item.bytes_sent += bytes;
                }
            }
            PeerEvent::Rtt { ms } => {
                if let Some(item) = self.metrics.get_mut(&conn_id) {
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
                self.write(&Frame::Signal { conn_id, json }).await?;
            }
            PeerEvent::ScreenLost {
                error: (code, message),
            } => {
                let json = json!({
                    "kind": "screen",
                    "lost": true,
                    "error": {"code": code, "message": message},
                });
                self.write(&Frame::Signal { conn_id, json }).await?;
            }
        }
        Ok(())
    }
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
