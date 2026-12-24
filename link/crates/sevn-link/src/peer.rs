//! One WebRTC peer on str0m (sans-IO) driven by a tokio UDP socket (plan 0065 D1).

use std::collections::VecDeque;
use std::net::{IpAddr, SocketAddr};
use std::sync::Arc;
use std::time::Instant;

use serde_json::{Value, json};
use str0m::channel::{ChannelConfig, ChannelId, Reliability};
use str0m::net::{Protocol, Receive};
use str0m::{Event, Input, Output, Rtc};
use tokio::net::UdpSocket;
use tokio::sync::mpsc;
use tracing::{debug, warn};

use crate::channels::{channel_for_text, closed_stream_label};
use crate::signal::{self, Outcome};

const SCTP_BUFFER: usize = 4 * 1024 * 1024;
const CLOSE_GRACE_MS: u64 = 200;

#[derive(Debug)]
pub enum PeerCommand {
    Signal(Value),
    Text { text: String },
    Binary { channel: String, bytes: Vec<u8> },
    Close { code: u16, reason: String },
}

#[derive(Debug)]
pub enum PeerEvent {
    Signal(Value),
    Open,
    Text {
        text: String,
    },
    Binary {
        channel: Option<String>,
        bytes: Vec<u8>,
    },
    Close {
        code: u16,
        reason: String,
    },
    Sent {
        bytes: u64,
    },
    Rtt {
        ms: f64,
    },
}

struct ChannelState {
    our_id: Option<u16>,
    label: String,
    id: ChannelId,
    open: bool,
}

enum Outbound {
    Text { channel: String, text: String },
    Binary { channel: String, bytes: Vec<u8> },
}

#[derive(Debug)]
pub struct PeerEnvelope {
    pub conn_id: String,
    pub event: PeerEvent,
}

/// Spawn a peer for one `conn_id`, starting from its initial offer signal.
pub fn spawn(
    conn_id: String,
    offer: Value,
    mut cmd_rx: mpsc::Receiver<PeerCommand>,
    event_tx: mpsc::Sender<PeerEnvelope>,
) -> tokio::task::JoinHandle<()> {
    tokio::spawn(async move {
        let (inner_tx, mut inner_rx) = mpsc::channel::<PeerEvent>(256);
        let id = conn_id.clone();
        let forward = tokio::spawn(async move {
            while let Some(event) = inner_rx.recv().await {
                if event_tx
                    .send(PeerEnvelope {
                        conn_id: id.clone(),
                        event,
                    })
                    .await
                    .is_err()
                {
                    break;
                }
            }
        });
        if let Err(err) = run_peer(&offer, &mut cmd_rx, &inner_tx).await {
            warn!(conn_id = %conn_id, error = %err, "peer ended with error");
            let _ = inner_tx
                .send(PeerEvent::Close {
                    code: 1011,
                    reason: "peer error".into(),
                })
                .await;
        }
        drop(inner_tx);
        let _ = forward.await;
    })
}

struct TaskGuard(Vec<tokio::task::JoinHandle<()>>);

impl Drop for TaskGuard {
    fn drop(&mut self) {
        for task in &self.0 {
            task.abort();
        }
    }
}

async fn run_peer(
    initial: &Value,
    cmd_rx: &mut mpsc::Receiver<PeerCommand>,
    event_tx: &mpsc::Sender<PeerEvent>,
) -> Result<(), String> {
    let mut sockets: Vec<(SocketAddr, Arc<UdpSocket>)> = Vec::new();
    for ip in signal::local::local_ipv4s() {
        let bind_addr = SocketAddr::new(IpAddr::V4(ip), 0);
        let std_sock = std::net::UdpSocket::bind(bind_addr).map_err(|err| err.to_string())?;
        std_sock
            .set_nonblocking(true)
            .map_err(|err| err.to_string())?;
        let addr = std_sock.local_addr().map_err(|err| err.to_string())?;
        let sock = Arc::new(UdpSocket::from_std(std_sock).map_err(|err| err.to_string())?);
        sockets.push((addr, sock));
    }
    if sockets.is_empty() {
        return Err("no local UDP address".into());
    }
    let local_addrs: Vec<SocketAddr> = sockets.iter().map(|(addr, _)| *addr).collect();

    let mut rtc = Rtc::builder()
        .set_sctp_max_buffered_amount(SCTP_BUFFER)
        .clear_codecs()
        .build(Instant::now());
    let candidates = signal::local::host_candidates(&mut rtc, &local_addrs);

    let (packet_tx, mut packet_rx) = mpsc::unbounded_channel::<(SocketAddr, Vec<u8>, SocketAddr)>();
    let mut readers = Vec::new();
    for (addr, sock) in &sockets {
        let sock = Arc::clone(sock);
        let tx = packet_tx.clone();
        let local = *addr;
        readers.push(tokio::spawn(async move {
            let mut buf = vec![0_u8; 16 * 1024];
            while let Ok((size, source)) = sock.recv_from(&mut buf).await {
                if tx.send((local, buf[..size].to_vec(), source)).is_err() {
                    break;
                }
            }
        }));
    }
    let _readers = TaskGuard(readers);

    let mut channels: Vec<ChannelState> = Vec::new();
    let mut outbound: VecDeque<Outbound> = VecDeque::new();
    let mut opened = false;
    let mut local_close = false;
    let mut close_deadline: Option<Instant> = None;

    handle_signal(&mut rtc, initial, &candidates, &mut channels, event_tx).await?;

    loop {
        // Drain outputs and events.
        let next_timeout = loop {
            match rtc.poll_output().map_err(|err| err.to_string())? {
                Output::Timeout(at) => break Some(at),
                Output::Transmit(transmit) => {
                    let sock = sockets
                        .iter()
                        .find(|(addr, _)| *addr == transmit.source)
                        .or_else(|| {
                            sockets
                                .iter()
                                .find(|(addr, _)| addr.ip() == transmit.source.ip())
                        })
                        .map(|(_, sock)| Arc::clone(sock));
                    if let Some(sock) = sock {
                        let _ = sock.send_to(&transmit.contents, transmit.destination).await;
                    }
                }
                Output::Event(event) => {
                    if let Some(reason) =
                        on_event(event, &mut channels, &mut opened, event_tx, local_close).await
                    {
                        let _ = event_tx
                            .send(PeerEvent::Close {
                                code: reason.0,
                                reason: reason.1,
                            })
                            .await;
                        return Ok(());
                    }
                }
            }
        };

        let _ = pump_outbound(&mut rtc, &mut channels, &mut outbound, event_tx).await?;

        if let Some(deadline) = close_deadline
            && Instant::now() >= deadline
        {
            return Ok(());
        }

        let now = Instant::now();
        let cap = close_deadline.unwrap_or(now + std::time::Duration::from_millis(200));
        let wake = if outbound.is_empty() {
            next_timeout.map_or(cap, |at| at.min(cap))
        } else {
            next_timeout
                .map_or(now + std::time::Duration::from_millis(10), |at| {
                    at.min(now + std::time::Duration::from_millis(10))
                })
                .min(cap)
        };

        tokio::select! {
            _ = tokio::time::sleep_until(tokio::time::Instant::from_std(wake)) => {
                let _ = rtc.handle_input(Input::Timeout(Instant::now()));
            }
            packet = packet_rx.recv() => {
                if let Some((destination, data, source)) = packet
                    && let Ok(message) =
                        Receive::new(Protocol::Udp, source, destination, &data)
                {
                    let _ = rtc.handle_input(Input::Receive(Instant::now(), message));
                }
            }
            command = cmd_rx.recv() => {
                match command {
                    None => return Ok(()),
                    Some(PeerCommand::Signal(value)) => {
                        handle_signal(&mut rtc, &value, &candidates, &mut channels, event_tx).await?;
                    }
                    Some(PeerCommand::Text { text }) => {
                        outbound.push_back(Outbound::Text {
                            channel: channel_for_text(&text).to_owned(),
                            text,
                        });
                    }
                    Some(PeerCommand::Binary { channel, bytes }) => {
                        if !channels.iter().any(|item| item.label == channel) {
                            let id = rtc
                                .direct_api()
                                .create_data_channel(dynamic_channel_config(&channel));
                            channels.push(ChannelState {
                                our_id: None,
                                label: channel.clone(),
                                id,
                                open: false,
                            });
                        }
                        outbound.push_back(Outbound::Binary { channel, bytes });
                    }
                    Some(PeerCommand::Close { .. }) => {
                        local_close = true;
                        let ids: Vec<ChannelId> = channels.iter().map(|c| c.id).collect();
                        for id in ids {
                            rtc.direct_api().close_data_channel(id);
                        }
                        let _ = rtc.close();
                        close_deadline = Some(Instant::now() + std::time::Duration::from_millis(CLOSE_GRACE_MS));
                    }
                }
            }
        }
    }
}

async fn handle_signal(
    rtc: &mut Rtc,
    value: &Value,
    candidates: &[String],
    channels: &mut Vec<ChannelState>,
    event_tx: &mpsc::Sender<PeerEvent>,
) -> Result<(), String> {
    let outcome = signal::dispatch(rtc, value, candidates, !channels.is_empty())
        .map_err(|err| err.to_string())?;
    match outcome {
        Outcome::Answer {
            sdp,
            candidates,
            channels: created,
        } => {
            for item in created {
                channels.push(ChannelState {
                    our_id: item.our_id,
                    label: item.label,
                    id: item.id,
                    open: false,
                });
            }
            let _ = event_tx
                .send(PeerEvent::Signal(json!({
                    "kind": "answer",
                    "sdp": sdp,
                    "candidates": candidates,
                })))
                .await;
        }
        Outcome::Close { .. } => {
            let _ = event_tx
                .send(PeerEvent::Close {
                    code: 1000,
                    reason: "closed".into(),
                })
                .await;
        }
        Outcome::Applied | Outcome::Ignored => {}
    }
    Ok(())
}

async fn on_event(
    event: Event,
    channels: &mut Vec<ChannelState>,
    opened: &mut bool,
    event_tx: &mpsc::Sender<PeerEvent>,
    local_close: bool,
) -> Option<(u16, String)> {
    match event {
        Event::ChannelOpen(id, label) => {
            if let Some(channel) = channels.iter_mut().find(|channel| channel.id == id) {
                channel.open = true;
            } else if let Ok(our_id) = label.parse::<u16>() {
                channels.push(ChannelState {
                    our_id: Some(our_id),
                    label,
                    id,
                    open: true,
                });
            } else {
                channels.push(ChannelState {
                    our_id: None,
                    label,
                    id,
                    open: true,
                });
            }
            let fixed_open = channels
                .iter()
                .filter(|channel| channel.our_id.is_some())
                .all(|channel| channel.open);
            let has_all = [0_u16, 1, 2].iter().all(|want| {
                channels
                    .iter()
                    .any(|channel| channel.our_id == Some(*want) && channel.open)
            });
            if !*opened && has_all && fixed_open {
                *opened = true;
                let _ = event_tx.send(PeerEvent::Open).await;
            }
        }
        Event::ChannelData(data) => {
            debug!(?data.id, binary = data.binary, len = data.data.len(), "channel data");
            if let Some(channel) = channels.iter().find(|channel| channel.id == data.id) {
                let label = channel.label.clone();
                if data.binary {
                    let channel_name = if label == "files" { None } else { Some(label) };
                    let _ = event_tx
                        .send(PeerEvent::Binary {
                            channel: channel_name,
                            bytes: data.data,
                        })
                        .await;
                } else {
                    let text = String::from_utf8_lossy(&data.data).into_owned();
                    let _ = event_tx.send(PeerEvent::Text { text }).await;
                }
            }
        }
        Event::ChannelClose(id) => {
            // Only losing a fixed channel ends the link; `stream:*` channels come and go.
            let fixed = channels
                .iter()
                .any(|channel| channel.id == id && channel.our_id.is_some());
            if fixed && !local_close {
                return Some((1000, "closed".into()));
            }
            channels.retain(|channel| channel.id != id || channel.our_id.is_some());
        }
        Event::Closed => {
            if !local_close {
                return Some((1000, "closed".into()));
            }
        }
        Event::IceConnectionStateChange(state) => {
            debug!(?state, "ice state");
        }
        Event::PeerStats(stats) => {
            let rtt = stats.rtt.or_else(|| {
                stats
                    .selected_candidate_pair
                    .as_ref()
                    .and_then(|pair| pair.current_round_trip_time)
            });
            if let Some(duration) = rtt {
                let _ = event_tx
                    .send(PeerEvent::Rtt {
                        ms: duration.as_secs_f64() * 1000.0,
                    })
                    .await;
            }
        }
        _ => {}
    }
    None
}

async fn pump_outbound(
    rtc: &mut Rtc,
    channels: &mut Vec<ChannelState>,
    outbound: &mut VecDeque<Outbound>,
    event_tx: &mpsc::Sender<PeerEvent>,
) -> Result<bool, String> {
    let mut progressed = false;
    while let Some(job) = outbound.front() {
        let label = match job {
            Outbound::Text { channel, .. } => channel,
            Outbound::Binary { channel, .. } => channel,
        };
        if label.starts_with("stream:") && !channels.iter().any(|item| item.label == *label) {
            // The peer closed this stream; its chunks must not hold up the other channels.
            outbound.pop_front();
            progressed = true;
            continue;
        }
        let Some(channel) = channels
            .iter()
            .find(|channel| channel.label == *label && channel.open)
        else {
            return Ok(progressed);
        };
        let id = channel.id;
        let (binary, payload) = match job {
            Outbound::Text { text, .. } => (false, text.as_bytes().to_vec()),
            Outbound::Binary { bytes, .. } => (true, bytes.clone()),
        };
        let written = {
            let Some(mut handle) = rtc.channel(id) else {
                return Ok(progressed);
            };
            handle
                .write(binary, &payload)
                .map_err(|err| err.to_string())?
        };
        if written {
            if let Some(Outbound::Text { text, .. }) = outbound.pop_front()
                && let Some(ended) = closed_stream_label(&text)
                && let Some(index) = channels.iter().position(|item| item.label == ended)
            {
                // SCTP resets the stream only after the peer has acknowledged its data.
                let finished = channels.remove(index);
                rtc.direct_api().close_data_channel(finished.id);
            }
            progressed = true;
            let _ = event_tx
                .send(PeerEvent::Sent {
                    bytes: payload.len() as u64,
                })
                .await;
        } else {
            break;
        }
    }
    Ok(progressed)
}

/// Parse a channel label back to a negotiated id, if fixed.
pub fn fixed_channel_id(label: &str) -> Option<u16> {
    match label {
        "rpc" => Some(0),
        "events" => Some(1),
        "files" => Some(2),
        _ => None,
    }
}

pub fn dynamic_channel_config(label: &str) -> ChannelConfig {
    ChannelConfig {
        label: label.to_owned(),
        ordered: true,
        reliability: Reliability::Reliable,
        negotiated: None,
        protocol: String::new(),
    }
}

pub fn socket_addr(port: u16) -> SocketAddr {
    SocketAddr::from(([127, 0, 0, 1], port))
}
