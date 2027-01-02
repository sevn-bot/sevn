//! Offerer peer loop for the sevn-link client (plan 0068 W2.1, D2–D6).

use std::collections::{HashSet, VecDeque};
use std::sync::Arc;
use std::time::{Duration, Instant};

use serde_json::{Value, json};
use str0m::change::{SdpAnswer, SdpPendingOffer};
use str0m::channel::ChannelId;
use str0m::media::{Direction, MediaKind};
use str0m::{Event, Input, Output, Rtc};
use tokio::sync::mpsc;
use tracing::{debug, warn};

use crate::channels::{CHANNEL_LABELS, CHANNEL_SPECS, closed_stream_label, stream_label};
use crate::client::video_rx::VideoReceiver;
use crate::client::{
    Channel, ClientCommand, HandshakeSigner, LinkConfig, LinkError, LinkState, Shared, Signaling,
    StreamHandle,
};
use crate::peer::dynamic_channel_config;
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
    pending_streams: Vec<StreamHandle>,
    video_rx: VideoReceiver,
    connected_emitted: bool,
    handshake: Option<EdgeHandshake>,
}

fn handshake_pending(state: &ClientState) -> bool {
    state
        .handshake
        .as_ref()
        .is_some_and(|handshake| !handshake.ready)
}

fn handshake_ready(state: &ClientState) -> bool {
    !handshake_pending(state)
}

struct EdgeHandshake {
    started: bool,
    challenge_seen: bool,
    challenge_verified: bool,
    ready: bool,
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
    mut pending_streams: Vec<StreamHandle>,
    cmd_rx: &mut mpsc::UnboundedReceiver<ClientCommand>,
    shared: &Arc<Shared>,
) {
    let _keep_signaling = signaling.clone();
    let _keep_signer = signer.clone();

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
    let mut held_commands: VecDeque<ClientCommand> = VecDeque::new();
    let (mut net, candidate_sdps) = if let Some(relay) = config.relay.as_ref() {
        let timeout = config
            .connect_timeout
            .unwrap_or(crate::turn::ALLOCATION_TIMEOUT);
        let allocation =
            crate::peer_net::relay_net_with_timeout(&mut rtc, &relay.credentials, timeout);
        tokio::pin!(allocation);
        let outcome = loop {
            tokio::select! {
                result = &mut allocation => break result,
                command = cmd_rx.recv() => match command {
                    None | Some(ClientCommand::Close) => {
                        emit_closed(shared, 1000, "closed");
                        let _ = reply.send(Err(LinkError::Stopped));
                        return;
                    }
                    Some(ClientCommand::Connect { reply: extra, .. }) => {
                        let _ = extra.send(Err(LinkError::AlreadyConnected));
                    }
                    Some(ClientCommand::OpenStream { handle }) => {
                        pending_streams.push(handle);
                    }
                    Some(other) => held_commands.push_back(other),
                }
            }
        };
        match outcome {
            Ok(value) => value,
            Err(err) => {
                let _ = reply.send(Err(LinkError::ConnectFailed(err)));
                return;
            }
        }
    } else {
        match crate::peer_net::local_net(&mut rtc) {
            Ok(value) => value,
            Err(err) => {
                let _ = reply.send(Err(LinkError::ConnectFailed(err)));
                return;
            }
        }
    };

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

    let mut outbound: VecDeque<Outbound> = VecDeque::new();
    let mut handshake_outbound: VecDeque<Outbound> = VecDeque::new();
    let mut pending: Option<SdpPendingOffer> = Some(pending);
    let mut pending_candidates: Vec<String> = Vec::new();
    let mut state = ClientState {
        channels,
        closed_streams: HashSet::new(),
        superseded: HashSet::new(),
        pending_streams,
        video_rx: VideoReceiver::new(),
        connected_emitted: false,
        handshake: config.relay.as_ref().map(|_| EdgeHandshake {
            started: false,
            challenge_seen: false,
            challenge_verified: false,
            ready: false,
        }),
    };
    while let Some(command) = held_commands.pop_front() {
        match command {
            ClientCommand::SendText { channel, text } => {
                outbound.push_back(Outbound::Text { channel, text });
            }
            ClientCommand::SendBinary { channel, bytes } => {
                outbound.push_back(Outbound::Binary { channel, bytes });
            }
            ClientCommand::OpenStream { handle } => state.pending_streams.push(handle),
            ClientCommand::Candidate { candidate } => pending_candidates.push(candidate),
            ClientCommand::Connect { reply: extra, .. } => {
                let _ = extra.send(Err(LinkError::AlreadyConnected));
            }
            ClientCommand::Close => {
                emit_closed(shared, 1000, "closed");
                return;
            }
            ClientCommand::Answer { .. } => {}
        }
    }
    let mut answer_applied = false;
    let mut closed_notified = false;
    let mut local_close = false;
    let mut close_deadline: Option<Instant> = None;

    loop {
        if let Err(err) = crate::peer_net::flush_relay(&mut net).await {
            warn!(error = %err, "client relay flush failed");
            emit_closed_once(shared, &mut closed_notified, 1011, "relay error");
            return;
        }
        let next_timeout = loop {
            match rtc.poll_output() {
                Ok(Output::Timeout(at)) => break Some(at),
                Ok(Output::Transmit(transmit)) => {
                    if let Err(err) = crate::peer_net::send_transmit(
                        &mut net,
                        transmit.source,
                        transmit.destination,
                        &transmit.contents,
                    )
                    .await
                    {
                        warn!(error = %err, "client relay transmit failed");
                        emit_closed_once(shared, &mut closed_notified, 1011, "relay error");
                        return;
                    }
                }
                Ok(Output::Event(event)) => {
                    if let Some((code, reason)) = handle_event(
                        event,
                        &mut rtc,
                        &mut state,
                        &EventContext {
                            shared,
                            config: &config,
                            signer: &signer,
                            local_close,
                        },
                        &mut handshake_outbound,
                    ) {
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
            match pump_outbound(&mut rtc, &mut state, &mut handshake_outbound, &mut outbound) {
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
        if !handshake_outbound.is_empty() || (handshake_ready(&state) && !outbound.is_empty()) {
            wake = wake.min(now + Duration::from_millis(10));
        }

        tokio::select! {
            _ = tokio::time::sleep_until(tokio::time::Instant::from_std(wake)) => {
                let _ = rtc.handle_input(Input::Timeout(Instant::now()));
            }
            input = crate::peer_net::next_input(&mut net) => {
                match crate::peer_net::handle_net_input(&mut net, &mut rtc, input).await {
                    Ok(false) => {}
                    Ok(true) => {
                        emit_closed_once(shared, &mut closed_notified, 1000, "closed");
                        return;
                    }
                    Err(err) => {
                        warn!(error = %err, "client relay input failed");
                        emit_closed_once(shared, &mut closed_notified, 1011, "relay error");
                        return;
                    }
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
                                        if let Err(err) = crate::peer_net::add_remote_candidate(
                                            &mut net,
                                            &mut rtc,
                                            &candidate,
                                        )
                                        .await
                                        {
                                            warn!(error = %err, "client relay candidate failed");
                                            emit_closed_once(shared, &mut closed_notified, 1011, "relay error");
                                            return;
                                        }
                                    }
                                    if handshake_ready(&state) {
                                        flush_pending_streams(&mut rtc, &mut state);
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
                            if let Err(err) = crate::peer_net::add_remote_candidate(
                                &mut net,
                                &mut rtc,
                                &candidate,
                            )
                            .await
                            {
                                warn!(error = %err, "client relay candidate failed");
                                emit_closed_once(shared, &mut closed_notified, 1011, "relay error");
                                return;
                            }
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
                        if answer_applied && handshake_ready(&state) {
                            ensure_stream_channel(&mut rtc, &mut state, &handle.id);
                        } else {
                            state.pending_streams.push(handle);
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

fn flush_pending_streams(rtc: &mut Rtc, state: &mut ClientState) {
    let handles = std::mem::take(&mut state.pending_streams);
    for handle in handles {
        ensure_stream_channel(rtc, state, &handle.id);
    }
}

fn start_edge_handshake(
    config: &LinkConfig,
    state: &mut ClientState,
    handshake_outbound: &mut VecDeque<Outbound>,
) {
    let Some(relay) = config.relay.as_ref() else {
        return;
    };
    let Some(handshake) = state.handshake.as_mut() else {
        return;
    };
    if handshake.started {
        return;
    }
    handshake.started = true;
    let hello = json!({
        "t": "hello",
        "proto": [1, 1],
        "client": config.client_name,
        "device": relay.device_id,
        "last_seq": 0,
        "caps": ["files"],
    });
    handshake_outbound.push_back(Outbound::Text {
        channel: Channel::Rpc,
        text: hello.to_string(),
    });
}

fn handle_edge_handshake(
    text: &str,
    rtc: &mut Rtc,
    state: &mut ClientState,
    shared: &Arc<Shared>,
    config: &LinkConfig,
    signer: &Arc<dyn HandshakeSigner>,
    handshake_outbound: &mut VecDeque<Outbound>,
) -> Option<(u16, String)> {
    let relay = config.relay.as_ref()?;
    let Ok(value) = serde_json::from_str::<Value>(text) else {
        return None;
    };
    let kind = value.get("t").and_then(Value::as_str).unwrap_or("");
    if kind == "challenge" {
        let (nonce, host, host_sig) = {
            let handshake = state.handshake.as_mut()?;
            if handshake.challenge_seen || handshake.ready {
                return Some((4001, "unauthorized".to_owned()));
            }
            handshake.challenge_seen = true;
            (
                value
                    .get("nonce")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .to_owned(),
                value
                    .get("host")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .to_owned(),
                value
                    .get("host_sig")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .to_owned(),
            )
        };
        if host != relay.host_id {
            return Some((4001, "unauthorized".to_owned()));
        }
        let Ok(nonce) = crate::handshake::b64u_decode(&nonce) else {
            return Some((4001, "unauthorized".to_owned()));
        };
        let Ok(prints) = crate::handshake::fingerprints_from_rtc(rtc) else {
            return Some((4001, "unauthorized".to_owned()));
        };
        let Ok(device_sig) = crate::client::edge::respond_to_challenge(
            signer.as_ref(),
            &nonce,
            &prints.local,
            &prints.remote,
            &host_sig,
        ) else {
            return Some((4001, "unauthorized".to_owned()));
        };
        if let Some(handshake) = state.handshake.as_mut() {
            handshake.challenge_verified = true;
        }
        handshake_outbound.push_back(Outbound::Text {
            channel: Channel::Rpc,
            text: json!({"t": "auth", "device_sig": device_sig}).to_string(),
        });
        return None;
    }
    if kind == "welcome" {
        let handshake = state.handshake.as_mut()?;
        if !handshake.challenge_verified || handshake.ready {
            return Some((4001, "unauthorized".to_owned()));
        }
        handshake.ready = true;
        state.connected_emitted = true;
        flush_pending_streams(rtc, state);
        if let Some(listener) = shared.listener() {
            listener.on_state(LinkState::Connected);
        }
        return None;
    }
    None
}

struct EventContext<'a> {
    shared: &'a Arc<Shared>,
    config: &'a LinkConfig,
    signer: &'a Arc<dyn HandshakeSigner>,
    local_close: bool,
}

fn handle_event(
    event: Event,
    rtc: &mut Rtc,
    state: &mut ClientState,
    context: &EventContext<'_>,
    handshake_outbound: &mut VecDeque<Outbound>,
) -> Option<(u16, String)> {
    let shared = context.shared;
    let config = context.config;
    let signer = context.signer;
    let local_close = context.local_close;
    match event {
        Event::ChannelOpen(id, label) => {
            if state.superseded.contains(&id) {
                return None;
            }
            if handshake_pending(state) && !is_fixed_label(&label) {
                // The edge can create data channels before the host key is verified.
                // Drop and close any peer-created stream without announcing it.
                rtc.direct_api().close_data_channel(id);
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
                if state.handshake.is_some() {
                    start_edge_handshake(config, state, handshake_outbound);
                } else {
                    state.connected_emitted = true;
                    if let Some(listener) = shared.listener() {
                        listener.on_state(LinkState::Connected);
                    }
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
                if handshake_pending(state) {
                    if data.binary || !matches!(channel, Channel::Rpc) {
                        return None;
                    }
                    let text = String::from_utf8_lossy(&data.data).into_owned();
                    return handle_edge_handshake(
                        &text,
                        rtc,
                        state,
                        shared,
                        config,
                        signer,
                        handshake_outbound,
                    );
                }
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
            if handshake_pending(state) {
                return None;
            }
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
    handshake_outbound: &mut VecDeque<Outbound>,
    outbound: &mut VecDeque<Outbound>,
) -> Result<bool, String> {
    let mut progressed = pump_queue(rtc, state, handshake_outbound)?;
    if handshake_ready(state) {
        progressed |= pump_queue(rtc, state, outbound)?;
    }
    Ok(progressed)
}

fn pump_queue(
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
