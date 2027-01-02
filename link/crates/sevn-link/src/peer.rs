//! One WebRTC peer on str0m (sans-IO) driven by a tokio UDP socket (plan 0065 D1, 0080 D6).
//!
//! Local sessions bind host UDP sockets; remote edge sessions allocate a TURN relay with the
//! host's edge credentials and advertise/use only relay candidates.

use std::collections::VecDeque;
use std::net::SocketAddr;
use std::time::{Duration, Instant};

use serde_json::{Value, json};
use str0m::channel::{ChannelConfig, ChannelId, Reliability};
use str0m::format::Codec;
use str0m::media::{MediaKind, MediaTime, Mid, Pt};
use str0m::{Event, Input, Output, Rtc};
use tokio::sync::mpsc;
use tracing::{debug, warn};

use crate::channels::{channel_for_text, closed_stream_label};
use crate::encode::EncodeError;
use crate::peer_net::PeerNet;
use crate::screen::{CaptureSource, ScreenError};
use crate::signal::{self, Outcome};
use crate::turn::TurnCredentials;
use crate::video_track::VideoTrack;

const SCTP_BUFFER: usize = 4 * 1024 * 1024;
const CLOSE_GRACE_MS: u64 = 200;
#[derive(Debug)]
pub enum PeerCommand {
    Signal(Value),
    Screen {
        attach: bool,
        request_id: Option<String>,
    },
    Text {
        text: String,
    },
    /// Send text on an explicit channel (used by relay-handshake tests).
    TextOn {
        channel: String,
        text: String,
    },
    Binary {
        channel: String,
        bytes: Vec<u8>,
    },
    Close {
        code: u16,
        reason: String,
    },
}

#[derive(Debug)]
pub enum PeerEvent {
    Signal(Value),
    Open {
        client_fp: Option<String>,
        host_fp: Option<String>,
    },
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
    Screen {
        request_id: String,
        /// `(code, message)` when capture could not start.
        error: Option<(String, String)>,
    },
    /// Capture ended while the viewer was attached: `(code, message)`.
    ScreenLost {
        error: (String, String),
    },
}

struct ChannelState {
    our_id: Option<u16>,
    label: String,
    id: ChannelId,
    open: bool,
}

struct PeerVideo {
    source: Option<CaptureSource>,
    track: Option<VideoTrack>,
    /// The answer accepted a video line. `mid` follows only once the peer is connected.
    negotiated: bool,
    mid: Option<Mid>,
    want_viewer: bool,
}

impl PeerVideo {
    fn new(source: Option<CaptureSource>) -> Self {
        let source = source.filter(|source| !matches!(source, CaptureSource::Disabled));
        Self {
            source,
            track: None,
            negotiated: false,
            mid: None,
            want_viewer: false,
        }
    }

    fn attach(&mut self, now: Instant) -> Result<(), ScreenError> {
        if self.source.is_some() && !self.negotiated {
            return Err(ScreenError::Capture(
                "this connection was set up without screen video".to_owned(),
            ));
        }
        if self.track.is_none() {
            let Some(source) = self.source.clone() else {
                return Err(ScreenError::Unsupported(
                    "screen capture is unavailable".to_owned(),
                ));
            };
            match VideoTrack::new(source) {
                Ok(track) => self.track = Some(track),
                Err(err) => {
                    warn!(error = %err, "video encoder unavailable");
                    return Err(ScreenError::Unsupported(
                        "screen capture is unavailable".to_owned(),
                    ));
                }
            }
        }
        let track = self
            .track
            .as_mut()
            .ok_or_else(|| ScreenError::Unsupported("screen capture is unavailable".to_owned()))?;
        track.attach_viewer(now)?;
        self.want_viewer = true;
        Ok(())
    }

    fn detach(&mut self) {
        self.want_viewer = false;
        if let Some(track) = self.track.as_mut() {
            track.detach_viewer();
        }
    }

    fn active(&self) -> bool {
        self.want_viewer
            && self.mid.is_some()
            && self.track.as_ref().is_some_and(VideoTrack::is_attached)
    }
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
///
/// `relay` is present for edge peers; otherwise the peer uses local host candidates.
pub fn spawn(
    conn_id: String,
    offer: Value,
    mut cmd_rx: mpsc::Receiver<PeerCommand>,
    event_tx: mpsc::Sender<PeerEnvelope>,
    screen_source: Option<CaptureSource>,
    relay: Option<TurnCredentials>,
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
        if let Err(err) = run_peer(&offer, &mut cmd_rx, &inner_tx, screen_source, relay).await {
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

async fn run_peer(
    initial: &Value,
    cmd_rx: &mut mpsc::Receiver<PeerCommand>,
    event_tx: &mpsc::Sender<PeerEvent>,
    screen_source: Option<CaptureSource>,
    relay: Option<TurnCredentials>,
) -> Result<(), String> {
    let mut rtc =
        signal::media::configure(Rtc::builder().set_sctp_max_buffered_amount(SCTP_BUFFER))
            .build(Instant::now());
    let mut video = PeerVideo::new(screen_source);

    let (mut net, candidates) = if let Some(credentials) = relay {
        crate::peer_net::relay_net(&mut rtc, &credentials).await?
    } else {
        crate::peer_net::local_net(&mut rtc)?
    };

    let mut channels: Vec<ChannelState> = Vec::new();
    let mut outbound: VecDeque<Outbound> = VecDeque::new();
    let mut opened = false;
    let mut local_close = false;
    let mut close_deadline: Option<Instant> = None;

    handle_signal(
        &mut rtc,
        &mut net,
        initial,
        &candidates,
        &mut channels,
        &mut video,
        event_tx,
    )
    .await?;

    loop {
        crate::peer_net::flush_relay(&mut net).await?;
        // Drain outputs and events.
        let next_timeout = loop {
            match rtc.poll_output().map_err(|err| err.to_string())? {
                Output::Timeout(at) => break Some(at),
                Output::Transmit(transmit) => {
                    crate::peer_net::send_transmit(
                        &mut net,
                        transmit.source,
                        transmit.destination,
                        &transmit.contents,
                    )
                    .await?;
                }
                Output::Event(event) => {
                    if let Some(reason) = on_event(
                        &mut rtc,
                        event,
                        &mut channels,
                        &mut opened,
                        event_tx,
                        local_close,
                        &mut video,
                    )
                    .await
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

        // A write only queues the message in str0m; poll again to put it on the wire now
        // instead of after the idle timer.
        let progressed = pump_outbound(&mut rtc, &mut channels, &mut outbound, event_tx).await?;
        if let Some(err) = pump_video(&mut rtc, &mut video) {
            warn!(error = %err, "screen capture lost");
            let error = (err.code().to_owned(), err.to_string());
            let _ = event_tx.send(PeerEvent::ScreenLost { error }).await;
        }
        if progressed {
            continue;
        }

        if let Some(deadline) = close_deadline
            && Instant::now() >= deadline
        {
            return Ok(());
        }

        let now = Instant::now();
        let mut cap = close_deadline.unwrap_or(now + Duration::from_millis(200));
        if video.active() {
            cap = cap.min(now + Duration::from_millis(10));
        }
        let mut wake = if outbound.is_empty() {
            next_timeout.map_or(cap, |at| at.min(cap))
        } else {
            next_timeout
                .map_or(now + std::time::Duration::from_millis(10), |at| {
                    at.min(now + std::time::Duration::from_millis(10))
                })
                .min(cap)
        };
        if wake <= now {
            let _ = rtc.handle_input(Input::Timeout(Instant::now()));
            wake = now + Duration::from_millis(2);
        }

        tokio::select! {
            _ = tokio::time::sleep_until(tokio::time::Instant::from_std(wake)) => {
                let _ = rtc.handle_input(Input::Timeout(Instant::now()));
            }
            input = crate::peer_net::next_input(&mut net) => {
                if crate::peer_net::handle_net_input(&mut net, &mut rtc, input).await? {
                    if !local_close {
                        let _ = event_tx
                            .send(PeerEvent::Close {
                                code: 1000,
                                reason: "closed".into(),
                            })
                            .await;
                    }
                    return Ok(());
                }
            }
            command = cmd_rx.recv() => {
                match command {
                    None => {
                        if !local_close {
                            let _ = event_tx
                                .send(PeerEvent::Close {
                                    code: 1000,
                                    reason: "closed".into(),
                                })
                                .await;
                        }
                        return Ok(());
                    }
                    Some(PeerCommand::Signal(value)) => {
                        handle_signal(&mut rtc, &mut net, &value, &candidates, &mut channels, &mut video, event_tx).await?;
                    }
                    Some(PeerCommand::Screen { attach, request_id }) => {
                        let result = if attach {
                            video.attach(Instant::now())
                        } else {
                            video.detach();
                            Ok(())
                        };
                        if let Some(request_id) = request_id {
                            let error = result
                                .err()
                                .map(|err| (err.code().to_owned(), err.to_string()));
                            let _ = event_tx
                                .send(PeerEvent::Screen { request_id, error })
                                .await;
                        } else if let Err(err) = result {
                            debug!(error = %err, "screen attach failed");
                        }
                    }
                    Some(PeerCommand::Text { text }) => {
                        outbound.push_back(Outbound::Text {
                            channel: channel_for_text(&text).to_owned(),
                            text,
                        });
                    }
                    Some(PeerCommand::TextOn { channel, text }) => {
                        outbound.push_back(Outbound::Text { channel, text });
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
        tokio::task::yield_now().await;
    }
}

async fn handle_signal(
    rtc: &mut Rtc,
    net: &mut PeerNet,
    value: &Value,
    candidates: &[String],
    channels: &mut Vec<ChannelState>,
    video: &mut PeerVideo,
    event_tx: &mpsc::Sender<PeerEvent>,
) -> Result<(), String> {
    if let Ok(signal::PeerSignal::Candidate { candidate, .. }) = signal::parse_signal(value) {
        crate::peer_net::add_remote_candidate(net, rtc, &candidate).await?;
        return Ok(());
    }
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
            // Port 0 marks a line that was refused.
            video.negotiated = sdp.lines().any(|line| {
                line.strip_prefix("m=video ")
                    .is_some_and(|rest| !rest.starts_with("0 "))
            });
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
    rtc: &mut Rtc,
    event: Event,
    channels: &mut Vec<ChannelState>,
    opened: &mut bool,
    event_tx: &mpsc::Sender<PeerEvent>,
    local_close: bool,
    video: &mut PeerVideo,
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
                let (client_fp, host_fp) = match crate::handshake::fingerprints_from_rtc(rtc) {
                    Ok(fps) => (Some(fps.remote), Some(fps.local)),
                    Err(_) => (None, None),
                };
                let _ = event_tx.send(PeerEvent::Open { client_fp, host_fp }).await;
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
        Event::MediaAdded(added) if added.kind == MediaKind::Video => {
            video.mid = Some(added.mid);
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

fn h264_payload_type(rtc: &mut Rtc, mid: Mid) -> Option<Pt> {
    let writer = rtc.writer(mid)?;
    writer
        .payload_params()
        .find(|params| {
            let spec = params.spec();
            spec.codec == Codec::H264
                && spec.format.profile_level_id == Some(signal::media::H264_PROFILE_LEVEL_ID)
                && spec.format.packetization_mode == Some(1)
        })
        .map(|params| params.pt())
}

/// Send the next due frame. Returns why the view was lost when capture cannot go on.
fn pump_video(rtc: &mut Rtc, video: &mut PeerVideo) -> Option<ScreenError> {
    if !rtc.is_connected() {
        return None;
    }
    let mid = video.mid?;
    let track = video.track.as_mut()?;
    let now = Instant::now();
    let result = track.advance(now)?;
    let frame = match result {
        Ok(frame) => frame,
        Err(err) => {
            debug!(error = %err, "screen frame skipped");
            let lost = track.is_lost(now, &err);
            if !lost {
                return None;
            }
            video.detach();
            return Some(match err {
                EncodeError::Capture(err) => err,
                EncodeError::Encoder(_) => {
                    ScreenError::Capture("the screen video could not be encoded".to_owned())
                }
            });
        }
    };
    let pt = h264_payload_type(rtc, mid)?;
    let timestamp = MediaTime::from_90khz(frame.timestamp_us * 90 / 1_000);
    let writer = rtc.writer(mid)?;
    let written = writer.write(pt, now, timestamp, frame.data);
    track.defer(Instant::now() + crate::video_track::FRAME_INTERVAL);
    if let Err(err) = written {
        debug!(error = %err, "video write failed");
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
