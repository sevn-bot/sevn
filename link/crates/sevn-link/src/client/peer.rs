//! Offerer peer loop for the sevn-link client (plan 0068 W2.1, D2–D6).

use std::collections::{HashSet, VecDeque};
use std::net::SocketAddr;
use std::sync::Arc;
use std::time::{Duration, Instant};

use str0m::change::{SdpAnswer, SdpPendingOffer};
use str0m::channel::ChannelId;
use str0m::media::{Direction, MediaKind};
use str0m::net::{Protocol, Receive};
use str0m::{Event, Input, Output, Rtc};
use tokio::sync::mpsc;
use tracing::{debug, warn};

use crate::channels::{CHANNEL_LABELS, CHANNEL_SPECS, closed_stream_label, stream_label};
use crate::client::video_rx::VideoReceiver;
use crate::client::{
    Channel, ClientCommand, HandshakeSigner, LinkConfig, LinkError, LinkState, Shared, Signaling,
    StreamHandle,
};
use crate::peer::{TaskGuard, dynamic_channel_config};
use crate::signal;

const SCTP_BUFFER: usize = 4 * 1024 * 1024;
const CLOSE_GRACE_MS: u64 = 200;
const H264_PT: u8 = 108;
const H264_RTX_PT: u8 = 109;
const H264_PROFILE_LEVEL_ID: u32 = 0x0042_e01f;

type Reply = std::sync::mpsc::Sender<Result<(), LinkError>>;

struct ChannelState {
    label: String,
    id: ChannelId,
    open: bool,
    announced: bool,
}

enum Outbound {
    Text { channel: Channel, text: String },
    Binary { channel: Channel, bytes: Vec<u8> },
}

struct ClientState {
    channels: Vec<ChannelState>,
    closed_streams: HashSet<String>,
    superseded: HashSet<ChannelId>,
    video_rx: VideoReceiver,
    connected_emitted: bool,
}

pub(crate) fn run_worker(
    config: LinkConfig,
    mut cmd_rx: mpsc::UnboundedReceiver<ClientCommand>,
    shared: Arc<Shared>,
) {
    let runtime = match tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
    {
        Ok(runtime) => runtime,
        Err(err) => {
            warn!(error = %err, "client runtime failed");
            return;
        }
    };
    runtime.block_on(async move {
        let mut pending_streams: Vec<StreamHandle> = Vec::new();
        loop {
            match cmd_rx.recv().await {
                None => return,
                Some(ClientCommand::Connect {
                    signaling,
                    signer,
                    reply,
                }) => {
                    run_client(
                        config,
                        signaling,
                        signer,
                        reply,
                        pending_streams,
                        &mut cmd_rx,
                        &shared,
                    )
                    .await;
                    return;
                }
                Some(ClientCommand::OpenStream { handle }) => pending_streams.push(handle),
                Some(ClientCommand::Close) => {
                    emit_closed(&shared, 1000, "closed");
                    return;
                }
                Some(_) => {}
            }
        }
    });
}

async fn run_client(
    config: LinkConfig,
    signaling: Arc<dyn Signaling>,
    signer: Arc<dyn HandshakeSigner>,
    reply: Reply,
    pending_streams: Vec<StreamHandle>,
    cmd_rx: &mut mpsc::UnboundedReceiver<ClientCommand>,
    shared: &Arc<Shared>,
) {
    let _keep_signaling = signaling.clone();
    let _keep_signer = signer.clone();

    let sockets = match signal::local::bind_udp_sockets() {
        Ok(sockets) => sockets,
        Err(err) => {
            let _ = reply.send(Err(LinkError::ConnectFailed(err)));
            return;
        }
    };
    let local_addrs: Vec<SocketAddr> = sockets.iter().map(|(addr, _)| *addr).collect();

    let mut builder = Rtc::builder()
        .set_sctp_max_buffered_amount(SCTP_BUFFER)
        .clear_codecs();
    builder.codec_config().add_h264(
        H264_PT.into(),
        Some(H264_RTX_PT.into()),
        true,
        H264_PROFILE_LEVEL_ID,
    );
    let mut rtc = builder.build(Instant::now());
    let candidate_sdps = signal::local::host_candidates(&mut rtc, &local_addrs);

    let mut change = rtc.sdp_api();
    let mut channels: Vec<ChannelState> = Vec::with_capacity(CHANNEL_SPECS.len());
    for (id, label) in CHANNEL_SPECS {
        let channel_id = change.add_channel_with_config(signal::local::channel_config(id, label));
        channels.push(ChannelState {
            label: label.to_owned(),
            id: channel_id,
            open: false,
            announced: false,
        });
    }
    let has_video = shared.video().is_some();
    if has_video {
        change.add_media(
            MediaKind::Video,
            Direction::RecvOnly,
            Some("sevn".to_owned()),
            Some("screen".to_owned()),
            None,
        );
    }
    let Some((offer, pending)) = change.apply() else {
        let _ = reply.send(Err(LinkError::ConnectFailed(
            "offer produced no changes".to_owned(),
        )));
        return;
    };
    let offer_sdp = offer.to_sdp_string();
    debug!(
        client = %config.client_name,
        video = has_video,
        "client sending offer"
    );

    emit_state(shared, LinkState::Connecting);
    signaling.send_offer(offer_sdp);
    for candidate in candidate_sdps {
        signaling.send_candidate(candidate);
    }
    if reply.send(Ok(())).is_err() {
        return;
    }

    let (packet_tx, mut packet_rx) = mpsc::unbounded_channel::<(SocketAddr, Vec<u8>, SocketAddr)>();
    let readers = signal::local::spawn_packet_readers(&sockets, packet_tx);
    let _readers = TaskGuard(readers);

    let mut outbound: VecDeque<Outbound> = VecDeque::new();
    let mut pending: Option<SdpPendingOffer> = Some(pending);
    let mut pending_candidates: Vec<String> = Vec::new();
    let mut pending_streams = pending_streams;
    let mut state = ClientState {
        channels,
        closed_streams: HashSet::new(),
        superseded: HashSet::new(),
        video_rx: VideoReceiver::new(),
        connected_emitted: false,
    };
    let mut answer_applied = false;
    let mut closed_notified = false;
    let mut local_close = false;
    let mut close_deadline: Option<Instant> = None;
    let diag_start = Instant::now();
    let mut diag_last = Instant::now();

    loop {
        let diag_gap = diag_last.elapsed();
        if diag_gap > Duration::from_millis(1000) {
            eprintln!("DIAG client-loop gap {:?} at +{:?}", diag_gap, diag_start.elapsed());
        }
        diag_last = Instant::now();
        let next_timeout = loop {
            match rtc.poll_output() {
                Ok(Output::Timeout(at)) => break Some(at),
                Ok(Output::Transmit(transmit)) => {
                    signal::local::send_transmit(
                        &sockets,
                        transmit.source,
                        transmit.destination,
                        &transmit.contents,
                    )
                    .await;
                }
                Ok(Output::Event(event)) => {
                    if let Some((code, reason)) =
                        handle_event(event, &mut rtc, &mut state, shared, local_close)
                    {
                        emit_closed_once(shared, &mut closed_notified, code, &reason);
                        return;
                    }
                }
                Err(err) => {
                    warn!(error = %err, "client rtc poll failed");
                    emit_closed_once(shared, &mut closed_notified, 1011, "rtc error");
                    return;
                }
            }
        };

        if !local_close {
            match pump_outbound(&mut rtc, &mut state, &mut outbound) {
                // A write only queues the message in str0m; poll again to put it on the
                // wire now instead of after the idle timer.
                Ok(true) => continue,
                Ok(false) => {}
                Err(err) => {
                    warn!(error = %err, "client write failed");
                    emit_closed_once(shared, &mut closed_notified, 1011, "write failed");
                    return;
                }
            }
        }

        if let Some(deadline) = close_deadline
            && Instant::now() >= deadline
        {
            return;
        }

        let now = Instant::now();
        let cap = close_deadline.unwrap_or(now + Duration::from_millis(200));
        let mut wake = next_timeout.map_or(cap, |at| at.min(cap));
        if !outbound.is_empty() {
            wake = wake.min(now + Duration::from_millis(10));
        }

        tokio::select! {
            _ = tokio::time::sleep_until(tokio::time::Instant::from_std(wake)) => {
                let _ = rtc.handle_input(Input::Timeout(Instant::now()));
            }
            packet = packet_rx.recv() => {
                if let Some((destination, data, source)) = packet
                    && let Ok(message) = Receive::new(Protocol::Udp, source, destination, &data)
                {
                    let _ = rtc.handle_input(Input::Receive(Instant::now(), message));
                }
            }
            command = cmd_rx.recv() => {
                match command {
                    None => {
                        emit_closed_once(shared, &mut closed_notified, 1000, "closed");
                        return;
                    }
                    Some(ClientCommand::Connect { reply, .. }) => {
                        let _ = reply.send(Err(LinkError::AlreadyConnected));
                    }
                    Some(ClientCommand::Answer { sdp, candidates }) => {
                        if answer_applied {
                            debug!("ignoring duplicate answer");
                        } else {
                            match apply_answer(&mut rtc, pending.take(), &sdp) {
                                Ok(()) => {
                                    answer_applied = true;
                                    for candidate in candidates.into_iter().chain(pending_candidates.drain(..)) {
                                        add_remote_candidate(&mut rtc, &candidate);
                                    }
                                    for handle in pending_streams.drain(..) {
                                        ensure_stream_channel(&mut rtc, &mut state, &handle.id);
                                    }
                                }
                                Err(err) => {
                                    warn!(error = %err, "client rejected answer");
                                    emit_closed_once(shared, &mut closed_notified, 1000, "answer rejected");
                                    return;
                                }
                            }
                        }
                    }
                    Some(ClientCommand::Candidate { candidate }) => {
                        if answer_applied {
                            add_remote_candidate(&mut rtc, &candidate);
                        } else {
                            pending_candidates.push(candidate);
                        }
                    }
                    Some(ClientCommand::SendText { channel, text }) => {
                        outbound.push_back(Outbound::Text { channel, text });
                    }
                    Some(ClientCommand::SendBinary { channel, bytes }) => {
                        outbound.push_back(Outbound::Binary { channel, bytes });
                    }
                    Some(ClientCommand::OpenStream { handle }) => {
                        if answer_applied {
                            ensure_stream_channel(&mut rtc, &mut state, &handle.id);
                        } else {
                            pending_streams.push(handle);
                        }
                    }
                    Some(ClientCommand::Close) => {
                        if !local_close {
                            local_close = true;
                            let ids: Vec<ChannelId> = state.channels.iter().map(|channel| channel.id).collect();
                            for id in ids {
                                rtc.direct_api().close_data_channel(id);
                            }
                            let _ = rtc.close();
                            emit_closed_once(shared, &mut closed_notified, 1000, "closed");
                            close_deadline = Some(Instant::now() + Duration::from_millis(CLOSE_GRACE_MS));
                        }
                    }
                }
            }
        }
    }
}

fn emit_state(shared: &Arc<Shared>, state: LinkState) {
    if let Some(listener) = shared.listener() {
        listener.on_state(state);
    }
}

fn emit_closed(shared: &Arc<Shared>, code: u16, reason: &str) {
    if let Some(listener) = shared.listener() {
        listener.on_close(code, reason.to_owned());
        listener.on_state(LinkState::Closed);
    }
}

fn emit_closed_once(shared: &Arc<Shared>, notified: &mut bool, code: u16, reason: &str) {
    if *notified {
        return;
    }
    *notified = true;
    emit_closed(shared, code, reason);
}

fn apply_answer(rtc: &mut Rtc, pending: Option<SdpPendingOffer>, sdp: &str) -> Result<(), String> {
    let pending = pending.ok_or_else(|| "no pending offer".to_owned())?;
    let answer = SdpAnswer::from_sdp_string(sdp).map_err(|err| err.to_string())?;
    rtc.sdp_api()
        .accept_answer(pending, answer)
        .map_err(|err| err.to_string())
}

fn add_remote_candidate(rtc: &mut Rtc, candidate: &str) {
    if let Err(err) = signal::local::add_candidate(rtc, candidate) {
        warn!(error = %err, "ignoring malformed remote candidate");
    }
}

fn is_fixed_label(label: &str) -> bool {
    CHANNEL_LABELS.contains(&label)
}

fn fixed_channels_open(channels: &[ChannelState]) -> bool {
    CHANNEL_LABELS.iter().all(|label| {
        channels
            .iter()
            .any(|channel| channel.label == *label && channel.open)
    })
}

fn close_channels_for_label(rtc: &mut Rtc, state: &mut ClientState, label: &str) {
    let ids: Vec<ChannelId> = state
        .channels
        .iter()
        .filter(|channel| channel.label == label)
        .map(|channel| channel.id)
        .collect();
    state.channels.retain(|channel| channel.label != label);
    for id in ids {
        if !is_fixed_label(label) {
            state.superseded.insert(id);
        }
        rtc.direct_api().close_data_channel(id);
    }
}

fn ensure_stream_channel(rtc: &mut Rtc, state: &mut ClientState, id: &str) {
    let label = stream_label(id);
    state.closed_streams.remove(&label);
    // A reopened stream always gets a fresh channel; closing any previous channel
    // keeps a late ChannelClose(old_id) from removing or poisoning the new label.
    close_channels_for_label(rtc, state, &label);
    let channel_id = rtc
        .direct_api()
        .create_data_channel(dynamic_channel_config(&label));
    state.channels.push(ChannelState {
        label,
        id: channel_id,
        open: false,
        announced: false,
    });
}

fn handle_event(
    event: Event,
    rtc: &mut Rtc,
    state: &mut ClientState,
    shared: &Arc<Shared>,
    local_close: bool,
) -> Option<(u16, String)> {
    if !matches!(event, Event::MediaData(_)) {
        eprintln!("DIAG client-event {}", format!("{event:?}").chars().take(90).collect::<String>());
    }
    match event {
        Event::ChannelOpen(id, label) => {
            if state.superseded.contains(&id) {
                return None;
            }
            let mut announce: Option<String> = None;
            if let Some(channel) = state.channels.iter_mut().find(|channel| channel.id == id) {
                channel.open = true;
                if !channel.announced {
                    channel.announced = true;
                    announce = Some(channel.label.clone());
                }
            } else if let Some(channel) = state
                .channels
                .iter_mut()
                .find(|channel| channel.label == label)
            {
                channel.id = id;
                channel.open = true;
                if !channel.announced {
                    channel.announced = true;
                    announce = Some(channel.label.clone());
                }
            } else {
                state.channels.push(ChannelState {
                    label: label.clone(),
                    id,
                    open: true,
                    announced: true,
                });
                announce = Some(label);
            }
            if let Some(label) = announce
                && let Some(channel) = Channel::from_label(&label)
                && let Some(listener) = shared.listener()
            {
                listener.on_open(channel);
            }
            if !state.connected_emitted && fixed_channels_open(&state.channels) {
                state.connected_emitted = true;
                if let Some(listener) = shared.listener() {
                    listener.on_state(LinkState::Connected);
                }
            }
        }
        Event::ChannelData(data) => {
            let channel = state
                .channels
                .iter()
                .find(|channel| channel.id == data.id)
                .and_then(|channel| Channel::from_label(&channel.label));
            if let Some(channel) = channel {
                if data.binary {
                    if let Some(listener) = shared.listener() {
                        listener.on_binary(channel, data.data);
                    }
                } else {
                    let text = String::from_utf8_lossy(&data.data).into_owned();
                    if let Some(ended) = closed_stream_label(&text)
                        && state.channels.iter().any(|item| item.label == ended)
                    {
                        // Forget the finished stream before the host's ChannelClose
                        // arrives, so an immediate reuse of the id gets a fresh channel.
                        close_channels_for_label(rtc, state, &ended);
                        state.closed_streams.insert(ended);
                    }
                    if let Some(listener) = shared.listener() {
                        listener.on_text(channel, text);
                    }
                }
            }
        }
        Event::ChannelClose(id) => {
            let index = state.channels.iter().position(|channel| channel.id == id)?;
            let removed = state.channels.remove(index);
            if is_fixed_label(&removed.label) {
                if !local_close {
                    return Some((1000, "closed".to_owned()));
                }
            } else {
                debug!(stream = %removed.label, "stream channel closed");
                if !state
                    .channels
                    .iter()
                    .any(|item| item.label == removed.label)
                {
                    state.closed_streams.insert(removed.label);
                }
            }
        }
        Event::Closed => {
            if !local_close {
                return Some((1000, "closed".to_owned()));
            }
        }
        Event::MediaData(data) => {
            if let Some(listener) = shared.video() {
                state
                    .video_rx
                    .push(&listener, data.time, &data.data, data.is_keyframe());
            }
        }
        Event::Connected => debug!("client rtc connected"),
        Event::IceConnectionStateChange(ice) => debug!(?ice, "client ice state"),
        _ => {}
    }
    None
}

fn pump_outbound(
    rtc: &mut Rtc,
    state: &mut ClientState,
    outbound: &mut VecDeque<Outbound>,
) -> Result<bool, String> {
    let mut progressed = false;
    while let Some(job) = outbound.front() {
        let channel = match job {
            Outbound::Text { channel, .. } | Outbound::Binary { channel, .. } => channel.clone(),
        };
        let label = channel.label();
        if label.starts_with("stream:") && state.closed_streams.contains(&label) {
            // The peer closed this stream; do not reopen it for queued chunks.
            outbound.pop_front();
            progressed = true;
            continue;
        }
        if let Some(id) = label.strip_prefix("stream:")
            && !state.channels.iter().any(|item| item.label == label)
        {
            ensure_stream_channel(rtc, state, id);
        }
        let Some(target) = state
            .channels
            .iter()
            .find(|item| item.label == label && item.open)
            .map(|item| item.id)
        else {
            return Ok(progressed);
        };
        let (binary, payload) = match job {
            Outbound::Text { text, .. } => (false, text.as_bytes().to_vec()),
            Outbound::Binary { bytes, .. } => (true, bytes.clone()),
        };
        let write_result = {
            let Some(mut handle) = rtc.channel(target) else {
                if label.starts_with("stream:") {
                    state.channels.retain(|item| item.id != target);
                    state.superseded.insert(target);
                    state.closed_streams.insert(label);
                    outbound.pop_front();
                    progressed = true;
                    continue;
                }
                return Ok(progressed);
            };
            handle
                .write(binary, &payload)
                .map_err(|err| err.to_string())
        };
        let written = match write_result {
            Ok(written) => written,
            Err(err) if label.starts_with("stream:") => {
                debug!(error = %err, stream = %label, "dropping write to closing stream channel");
                if let Some(index) = state.channels.iter().position(|item| item.id == target) {
                    let removed = state.channels.remove(index);
                    state.superseded.insert(removed.id);
                    state.closed_streams.insert(removed.label);
                }
                rtc.direct_api().close_data_channel(target);
                outbound.pop_front();
                progressed = true;
                continue;
            }
            Err(err) => return Err(err),
        };
        if !written {
            break;
        }
        progressed = true;
        if let Some(Outbound::Text { text, .. }) = outbound.pop_front()
            && let Some(ended) = closed_stream_label(&text)
            && let Some(index) = state.channels.iter().position(|item| item.label == ended)
        {
            let finished = state.channels.remove(index);
            state.superseded.insert(finished.id);
            rtc.direct_api().close_data_channel(finished.id);
            debug!(stream = %finished.label, "closed our finished stream channel");
            state.closed_streams.insert(finished.label);
        }
    }
    Ok(progressed)
}
