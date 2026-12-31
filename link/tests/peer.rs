//! End-to-end peer tests through the sevn-link binary and Unix socket (plan 0065 W1.2).

use std::net::SocketAddr;
use std::path::PathBuf;
use std::process::{Child, Command, Stdio};
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use serde_json::{Value, json};
use sevn_link_proto::{Frame, HELLO_VERSION, decode_frame, encode_frame, validate_hello};
use sha2::{Digest, Sha256};
use str0m::Candidate;
use str0m::change::{SdpAnswer, SdpPendingOffer};
use str0m::channel::{ChannelConfig, ChannelId, Reliability};
use str0m::net::{Protocol, Receive};
use str0m::{Event, Input, Output, Rtc};
use tokio::io::{AsyncRead, AsyncReadExt, AsyncWrite, AsyncWriteExt};
use tokio::net::{UdpSocket, UnixListener, UnixStream};
use tokio::sync::mpsc;
use tokio::time::timeout;

const RPC: u16 = 0;
const EVENTS: u16 = 1;
const FILES: u16 = 2;

struct ChildGuard(Child);
impl Drop for ChildGuard {
    fn drop(&mut self) {
        let _ = self.0.kill();
        let _ = self.0.wait();
    }
}

static SOCK_SEQ: AtomicU64 = AtomicU64::new(1);

fn temp_sock() -> PathBuf {
    let nanos = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    let seq = SOCK_SEQ.fetch_add(1, Ordering::Relaxed);
    std::env::temp_dir().join(format!(
        "sevn-link-test-{}-{nanos}-{seq}.sock",
        std::process::id()
    ))
}

async fn send_frame<W: AsyncWrite + Unpin>(stream: &mut W, frame: &Frame) {
    let bytes = encode_frame(frame).expect("encode frame");
    stream.write_all(&bytes).await.expect("write frame");
    stream.flush().await.expect("flush");
}

async fn read_raw<R: AsyncRead + Unpin>(stream: &mut R) -> Frame {
    let mut prefix = [0_u8; 4];
    timeout(Duration::from_secs(5), stream.read_exact(&mut prefix))
        .await
        .expect("read frame prefix timed out")
        .expect("read prefix");
    let len = u32::from_be_bytes(prefix) as usize;
    let mut full = Vec::with_capacity(4 + len);
    full.extend_from_slice(&prefix);
    full.resize(4 + len, 0);
    timeout(Duration::from_secs(5), stream.read_exact(&mut full[4..]))
        .await
        .expect("read frame body timed out")
        .expect("read body");
    decode_frame(&full).expect("decode frame")
}

async fn read_until<F>(stream: &mut UnixStream, mut pred: F) -> Frame
where
    F: FnMut(&Frame) -> bool,
{
    let deadline = Instant::now() + Duration::from_secs(5);
    loop {
        let left = deadline.saturating_duration_since(Instant::now());
        assert!(!left.is_zero(), "frame did not arrive in time");
        let frame = timeout(left, read_raw(stream))
            .await
            .expect("frame timeout");
        if pred(&frame) {
            return frame;
        }
    }
}

async fn read_frame_pumping(
    stream: &mut UnixStream,
    peer: &mut TestPeer,
    pending: &mut Vec<u8>,
) -> Frame {
    let deadline = Instant::now() + Duration::from_secs(5);
    loop {
        if pending.len() >= 4 {
            let len = u32::from_be_bytes([pending[0], pending[1], pending[2], pending[3]]) as usize;
            if pending.len() >= 4 + len {
                let frame: Vec<u8> = pending.drain(..4 + len).collect();
                return decode_frame(&frame).expect("decode frame");
            }
        }
        peer.step().await;
        let mut tmp = [0_u8; 64 * 1024];
        match stream.try_read(&mut tmp) {
            Ok(0) => panic!("stream closed"),
            Ok(size) => pending.extend_from_slice(&tmp[..size]),
            Err(err) if err.kind() == std::io::ErrorKind::WouldBlock => {
                assert!(Instant::now() < deadline, "frame did not arrive in time");
                tokio::time::sleep(Duration::from_millis(1)).await;
            }
            Err(err) => panic!("stream read failed: {err}"),
        }
    }
}

async fn start_link() -> (ChildGuard, UnixStream) {
    start_link_with(&[]).await
}

async fn start_link_with(extra_args: &[&str]) -> (ChildGuard, UnixStream) {
    let path = temp_sock();
    let listener = UnixListener::bind(&path).expect("bind unix listener");
    let child = Command::new(env!("CARGO_BIN_EXE_sevn-link"))
        .args(["--sock", path.to_str().expect("path"), "--log-json"])
        .args(extra_args)
        .stdout(Stdio::null())
        .stderr(Stdio::inherit())
        .spawn()
        .expect("spawn sevn-link");
    let guard = ChildGuard(child);
    let (mut stream, _) = timeout(Duration::from_secs(5), listener.accept())
        .await
        .expect("accept timed out")
        .expect("accept link");
    let hello = read_raw(&mut stream).await;
    assert_eq!(validate_hello(&hello), Ok(HELLO_VERSION));
    send_frame(
        &mut stream,
        &Frame::Hello {
            version: HELLO_VERSION,
        },
    )
    .await;
    let _ = std::fs::remove_file(&path);
    (guard, stream)
}

struct TestPeer {
    rtc: Rtc,
    sock: UdpSocket,
    local_addr: SocketAddr,
    pending: Option<SdpPendingOffer>,
    channels: Vec<(u16, String, ChannelId, bool)>,
    received: Vec<(u16, Vec<u8>)>,
    closed: bool,
    closed_labels: Vec<String>,
}

impl TestPeer {
    async fn new() -> Self {
        let sock = UdpSocket::bind("127.0.0.1:0").await.expect("bind peer udp");
        let local_addr = sock.local_addr().expect("local addr");
        let mut rtc = Rtc::builder().clear_codecs().build(Instant::now());
        let candidate = Candidate::host(local_addr, "udp").expect("host candidate");
        let _ = rtc.add_local_candidate(candidate);
        Self {
            rtc,
            sock,
            local_addr,
            pending: None,
            channels: Vec::new(),
            received: Vec::new(),
            closed: false,
            closed_labels: Vec::new(),
        }
    }

    fn create_offer(&mut self) -> (String, String) {
        let mut change = self.rtc.sdp_api();
        let specs = [(RPC, "rpc"), (EVENTS, "events"), (FILES, "files")];
        for (id, label) in specs {
            let channel_id = change.add_channel_with_config(ChannelConfig {
                label: label.to_owned(),
                ordered: true,
                reliability: Reliability::Reliable,
                negotiated: Some(id),
                protocol: String::new(),
            });
            self.channels
                .push((id, label.to_owned(), channel_id, false));
        }
        let (offer, pending) = change.apply().expect("apply offer");
        self.pending = Some(pending);
        let candidate = Candidate::host(self.local_addr, "udp").expect("candidate");
        (offer.to_sdp_string(), candidate.to_sdp_string())
    }

    fn accept_answer(&mut self, sdp: &str, candidates: &[String]) {
        let answer = SdpAnswer::from_sdp_string(sdp).expect("answer sdp");
        let pending = self.pending.take().expect("pending offer");
        self.rtc
            .sdp_api()
            .accept_answer(pending, answer)
            .expect("accept answer");
        for item in candidates {
            let line = item.trim().trim_start_matches("a=");
            if let Ok(candidate) = Candidate::from_sdp_string(line) {
                self.rtc.add_remote_candidate(candidate);
            }
        }
    }

    async fn step(&mut self) {
        let _ = self.rtc.handle_input(Input::Timeout(Instant::now()));
        loop {
            match self.rtc.poll_output().expect("poll output") {
                Output::Timeout(_) => break,
                Output::Transmit(transmit) => {
                    let _ = self
                        .sock
                        .send_to(&transmit.contents, transmit.destination)
                        .await;
                }
                Output::Event(event) => match event {
                    Event::ChannelOpen(id, label) => {
                        if let Some(item) = self.channels.iter_mut().find(|item| item.2 == id) {
                            item.3 = true;
                        } else {
                            self.channels.push((255, label, id, true));
                        }
                    }
                    Event::ChannelData(data) => {
                        if let Some(item) = self.channels.iter().find(|item| item.2 == data.id) {
                            self.received.push((item.0, data.data));
                        }
                    }
                    Event::ChannelClose(id) => {
                        self.closed = true;
                        if let Some(item) = self.channels.iter().find(|item| item.2 == id) {
                            self.closed_labels.push(item.1.clone());
                        }
                    }
                    Event::Closed => self.closed = true,
                    _ => {}
                },
            }
        }
        let mut buf = [0_u8; 16 * 1024];
        if let Ok(Ok((size, source))) =
            timeout(Duration::from_millis(2), self.sock.recv_from(&mut buf)).await
            && let Ok(received) = Receive::new(Protocol::Udp, source, self.local_addr, &buf[..size])
        {
            let _ = self
                .rtc
                .handle_input(Input::Receive(Instant::now(), received));
        }
        self.channels.sort_by_key(|item| item.0);
    }

    async fn pump_for(&mut self, duration: Duration) {
        let deadline = Instant::now() + duration;
        while Instant::now() < deadline {
            self.step().await;
            tokio::time::sleep(Duration::from_millis(2)).await;
        }
    }

    async fn wait_open(&mut self, want: &[u16], limit: Duration) {
        let deadline = Instant::now() + limit;
        loop {
            self.step().await;
            let open: Vec<u16> = self
                .channels
                .iter()
                .filter(|item| item.3)
                .map(|item| item.0)
                .collect();
            if want.iter().all(|id| open.contains(id)) {
                return;
            }
            if Instant::now() > deadline {
                panic!("channels did not open: have {open:?}, want {want:?}");
            }
            tokio::time::sleep(Duration::from_millis(2)).await;
        }
    }

    fn channel_id(&self, our_id: u16) -> ChannelId {
        self.channels
            .iter()
            .find(|item| item.0 == our_id)
            .map(|item| item.2)
            .expect("channel id")
    }

    async fn write_text(&mut self, our_id: u16, text: &str) {
        let id = self.channel_id(our_id);
        let deadline = Instant::now() + Duration::from_secs(5);
        loop {
            self.step().await;
            let accepted = match self.rtc.channel(id) {
                Some(mut channel) => channel
                    .write(false, text.as_bytes())
                    .expect("channel write"),
                None => false,
            };
            if accepted {
                return;
            }
            assert!(Instant::now() < deadline, "channel write timed out");
            tokio::time::sleep(Duration::from_millis(2)).await;
        }
    }

    async fn wait_received(&mut self, our_id: u16, expected: &str, limit: Duration) {
        let deadline = Instant::now() + limit;
        loop {
            self.step().await;
            if self
                .received
                .iter()
                .any(|(id, bytes)| *id == our_id && bytes == expected.as_bytes())
            {
                return;
            }
            if Instant::now() > deadline {
                panic!(
                    "channel {our_id} did not receive {expected:?}; got {:?}",
                    self.received
                );
            }
            tokio::time::sleep(Duration::from_millis(2)).await;
        }
    }
}

async fn open_peer(stream: &mut UnixStream, conn_id: &str) -> TestPeer {
    let mut peer = TestPeer::new().await;
    let (offer, candidate) = peer.create_offer();
    send_frame(
        stream,
        &Frame::Signal {
            conn_id: conn_id.to_owned(),
            json: json!({"kind": "offer", "sdp": offer}),
        },
    )
    .await;
    send_frame(
        stream,
        &Frame::Signal {
            conn_id: conn_id.to_owned(),
            json: json!({"kind": "candidate", "candidate": candidate}),
        },
    )
    .await;
    let wanted = conn_id.to_owned();
    let frame = read_until(stream, move |frame| match frame {
        Frame::Signal { conn_id, json } => {
            *conn_id == wanted && json.get("kind").and_then(Value::as_str) == Some("answer")
        }
        _ => false,
    })
    .await;
    if let Frame::Signal { json, .. } = frame {
        let sdp = json.get("sdp").and_then(Value::as_str).expect("answer sdp");
        let candidates = json
            .get("candidates")
            .and_then(Value::as_array)
            .map(|items| {
                items
                    .iter()
                    .filter_map(Value::as_str)
                    .map(str::to_owned)
                    .collect::<Vec<_>>()
            })
            .unwrap_or_default();
        peer.accept_answer(sdp, &candidates);
    }
    peer.wait_open(&[RPC, EVENTS, FILES], Duration::from_secs(8))
        .await;
    peer
}

#[tokio::test]
async fn offer_answer_opens_three_channels() {
    let (_guard, mut stream) = start_link().await;
    let peer = open_peer(&mut stream, "conn-open").await;
    let labels: Vec<&str> = peer
        .channels
        .iter()
        .filter(|item| item.3)
        .map(|item| item.1.as_str())
        .collect();
    assert_eq!(labels, vec!["rpc", "events", "files"]);
    let open = read_until(&mut stream, |frame| matches!(frame, Frame::ConnOpen { .. })).await;
    match open {
        Frame::ConnOpen {
            conn_id, transport, ..
        } => {
            assert_eq!(conn_id, "conn-open");
            assert_eq!(transport, "webrtc");
        }
        _ => unreachable!(),
    }
}

#[tokio::test]
async fn text_frames_forwarded_to_socket() {
    let (_guard, mut stream) = start_link().await;
    let mut peer = open_peer(&mut stream, "conn-text").await;

    peer.write_text(RPC, "from-peer-rpc").await;
    peer.pump_for(Duration::from_millis(120)).await;
    let frame = read_until(
        &mut stream,
        |frame| matches!(frame, Frame::ConnText { text, .. } if text == "from-peer-rpc"),
    )
    .await;
    assert!(matches!(frame, Frame::ConnText { .. }));

    peer.write_text(EVENTS, "from-peer-events").await;
    peer.pump_for(Duration::from_millis(120)).await;
    read_until(
        &mut stream,
        |frame| matches!(frame, Frame::ConnText { text, .. } if text == "from-peer-events"),
    )
    .await;

    let event_text = json!({"t": "evt", "s": 1, "k": "system.ping", "d": {}}).to_string();
    send_frame(
        &mut stream,
        &Frame::ConnText {
            conn_id: "conn-text".into(),
            text: event_text.clone(),
        },
    )
    .await;
    peer.wait_received(EVENTS, &event_text, Duration::from_secs(5))
        .await;

    let response_text = json!({"t": "res", "id": "1", "r": {}}).to_string();
    send_frame(
        &mut stream,
        &Frame::ConnText {
            conn_id: "conn-text".into(),
            text: response_text.clone(),
        },
    )
    .await;
    peer.wait_received(RPC, &response_text, Duration::from_secs(5))
        .await;
}

#[tokio::test]
async fn close_propagates_both_ways() {
    let (_guard, mut stream) = start_link().await;

    // Peer closes a channel -> sevn-link reports conn.close to the host socket.
    let mut peer = open_peer(&mut stream, "conn-close-a").await;
    let rpc = peer.channel_id(RPC);
    peer.rtc.direct_api().close_data_channel(rpc);
    peer.pump_for(Duration::from_millis(200)).await;
    let closed = read_until(
        &mut stream,
        |frame| matches!(frame, Frame::ConnClose { conn_id, .. } if conn_id == "conn-close-a"),
    )
    .await;
    match closed {
        Frame::ConnClose { code, .. } => assert_eq!(code, 1000),
        _ => unreachable!(),
    }

    // Host sends conn.close -> the peer sees its data channels close or the DTLS close.
    let mut peer_b = open_peer(&mut stream, "conn-close-b").await;
    send_frame(
        &mut stream,
        &Frame::ConnClose {
            conn_id: "conn-close-b".into(),
            code: 1000,
            reason: "closed".into(),
        },
    )
    .await;
    let deadline = Instant::now() + Duration::from_secs(5);
    loop {
        peer_b.step().await;
        if peer_b.closed || peer_b.channels.iter().any(|item| !item.3) {
            break;
        }
        assert!(Instant::now() < deadline, "peer did not observe close");
        tokio::time::sleep(Duration::from_millis(5)).await;
    }
}

#[tokio::test]
async fn files_channel_10mb_sha256() {
    let (_guard, mut stream) = start_link().await;
    let mut peer = open_peer(&mut stream, "conn-files").await;
    let blob: Vec<u8> = (0..10 * 1024 * 1024)
        .map(|index| ((index * 31 + 7) % 251) as u8)
        .collect();
    let expected = Sha256::digest(&blob);
    let files = peer.channel_id(FILES);
    let mut received = Vec::with_capacity(blob.len());
    let mut pending = Vec::new();
    for chunk in blob.chunks(16 * 1024) {
        let deadline = Instant::now() + Duration::from_secs(5);
        loop {
            peer.step().await;
            let accepted = match peer.rtc.channel(files) {
                Some(mut channel) => channel.write(true, chunk).expect("files write"),
                None => false,
            };
            if accepted {
                break;
            }
            assert!(Instant::now() < deadline, "files write timed out");
            tokio::time::sleep(Duration::from_millis(2)).await;
        }
        loop {
            let frame = read_frame_pumping(&mut stream, &mut peer, &mut pending).await;
            if let Frame::ConnBinary { bytes, .. } = frame {
                received.extend_from_slice(&bytes);
                break;
            }
        }
    }
    assert_eq!(received.len(), blob.len());
    assert_eq!(
        format!("{:x}", Sha256::digest(&received)),
        format!("{expected:x}")
    );
}

#[tokio::test]
async fn finished_streams_close_their_channels() {
    const STREAMS: usize = 40;
    const CHUNKS: usize = 3;
    let (_guard, mut stream) = start_link().await;
    let mut peer = open_peer(&mut stream, "conn-streams").await;

    for index in 0..STREAMS {
        for _ in 0..CHUNKS {
            send_frame(
                &mut stream,
                &Frame::ConnBinary {
                    conn_id: "conn-streams".into(),
                    bytes: vec![index as u8; 16 * 1024],
                    channel: Some(format!("stream:{index}")),
                },
            )
            .await;
        }
        let close =
            json!({"t": "stream.close", "stream_id": index.to_string(), "reason": "complete"});
        send_frame(
            &mut stream,
            &Frame::ConnText {
                conn_id: "conn-streams".into(),
                text: close.to_string(),
            },
        )
        .await;
    }

    let deadline = Instant::now() + Duration::from_secs(15);
    while peer.closed_labels.len() < STREAMS {
        peer.step().await;
        assert!(
            Instant::now() < deadline,
            "only {} of {STREAMS} stream channels closed",
            peer.closed_labels.len()
        );
    }
    let mut labels = peer.closed_labels.clone();
    labels.sort();
    let mut expected: Vec<String> = (0..STREAMS)
        .map(|index| format!("stream:{index}"))
        .collect();
    expected.sort();
    assert_eq!(labels, expected);
    for index in 0..STREAMS {
        let bytes: usize = peer
            .received
            .iter()
            .filter(|(id, data)| *id == 255 && data[0] == index as u8)
            .map(|(_, data)| data.len())
            .sum();
        assert_eq!(bytes, CHUNKS * 16 * 1024, "stream {index} lost data");
    }

    // The link outlives its streams: the fixed channels still carry both directions.
    peer.write_text(RPC, "still-here").await;
    peer.pump_for(Duration::from_millis(120)).await;
    let frame = read_until(&mut stream, |frame| {
        matches!(frame, Frame::ConnClose { .. })
            || matches!(frame, Frame::ConnText { text, .. } if text == "still-here")
    })
    .await;
    assert!(matches!(frame, Frame::ConnText { .. }), "the link closed");
}

#[tokio::test]
async fn command_flood_does_not_starve_inbound_peer_packets() {
    let (_guard, mut stream) = start_link().await;
    let mut peer = open_peer(&mut stream, "conn-fair-a").await;
    let (mut reader, mut writer) = stream.into_split();
    let (frame_tx, mut frame_rx) = mpsc::unbounded_channel::<Frame>();
    let reader_task = tokio::spawn(async move {
        loop {
            let frame = read_raw(&mut reader).await;
            if frame_tx.send(frame).is_err() {
                break;
            }
        }
    });
    let stop = Arc::new(AtomicBool::new(false));
    let stop_flag = Arc::clone(&stop);
    let flood = tokio::spawn(async move {
        let mut index = 0_u64;
        while !stop_flag.load(Ordering::Relaxed) {
            let frame = Frame::Signal {
                conn_id: "conn-fair-a".into(),
                json: json!({"kind": "screen", "attach": false}),
            };
            send_frame(&mut writer, &frame).await;
            index = index.wrapping_add(1);
            if index.is_multiple_of(64) {
                tokio::task::yield_now().await;
            }
        }
    });

    tokio::time::sleep(Duration::from_millis(80)).await;
    peer.write_text(RPC, "inbound-under-command-flood").await;
    let started = Instant::now();
    let deadline = started + Duration::from_secs(2);
    let mut saw = false;
    while Instant::now() < deadline {
        peer.step().await;
        while let Ok(frame) = frame_rx.try_recv() {
            if matches!(frame, Frame::ConnText { text, .. } if text == "inbound-under-command-flood")
            {
                saw = true;
                break;
            }
        }
        if saw {
            break;
        }
        tokio::time::sleep(Duration::from_millis(2)).await;
    }
    stop.store(true, Ordering::Relaxed);
    flood.abort();
    reader_task.abort();
    assert!(
        saw,
        "an inbound peer packet was starved while host commands flooded"
    );
    assert!(
        started.elapsed() < Duration::from_secs(2),
        "inbound packet waited for the whole command flood"
    );
}

#[tokio::test]
async fn packet_flood_does_not_starve_host_commands() {
    let (_guard, mut stream) = start_link().await;
    let mut peer = open_peer(&mut stream, "conn-fair-b").await;
    let (mut reader, mut writer) = stream.into_split();
    let drain = tokio::spawn(async move {
        loop {
            let _ = read_raw(&mut reader).await;
        }
    });
    let marker = "host-command-under-packet-flood";
    let started = Instant::now();
    let mut queued = 0_usize;
    let prefill = started + Duration::from_millis(100);
    while Instant::now() < prefill {
        peer.step().await;
        let id = peer.channel_id(RPC);
        if let Some(mut channel) = peer.rtc.channel(id) {
            for _ in 0..32 {
                if channel
                    .write(false, b"packet-flood-message")
                    .expect("channel write")
                {
                    queued += 1;
                } else {
                    break;
                }
            }
        }
        tokio::time::sleep(Duration::from_millis(1)).await;
    }
    send_frame(
        &mut writer,
        &Frame::ConnText {
            conn_id: "conn-fair-b".into(),
            text: marker.into(),
        },
    )
    .await;
    let deadline = Instant::now() + Duration::from_secs(3);
    let mut received = false;
    while Instant::now() < deadline {
        peer.step().await;
        if peer
            .received
            .iter()
            .any(|(id, bytes)| *id == RPC && bytes == marker.as_bytes())
        {
            received = true;
            break;
        }
        let id = peer.channel_id(RPC);
        if let Some(mut channel) = peer.rtc.channel(id) {
            for _ in 0..32 {
                if channel
                    .write(false, b"packet-flood-message")
                    .expect("channel write")
                {
                    queued += 1;
                } else {
                    break;
                }
            }
        }
        tokio::time::sleep(Duration::from_millis(1)).await;
    }
    drain.abort();
    assert!(
        received,
        "a host command was starved by inbound packets ({queued} queued)"
    );
}

#[tokio::test]
async fn screen_attach_failure_is_reported_over_the_bridge() {
    let (_guard, mut stream) = start_link_with(&["--screen-source", "none"]).await;
    let _peer = open_peer(&mut stream, "conn-screen-fail").await;
    send_frame(
        &mut stream,
        &Frame::Signal {
            conn_id: "conn-screen-fail".into(),
            json: json!({"kind": "screen", "attach": true, "request_id": "fail-1"}),
        },
    )
    .await;
    let response = read_until(&mut stream, |frame| match frame {
        Frame::Signal { conn_id, json } => {
            conn_id == "conn-screen-fail"
                && json.get("kind").and_then(Value::as_str) == Some("screen")
                && json.get("request_id").and_then(Value::as_str) == Some("fail-1")
        }
        _ => false,
    })
    .await;
    let Frame::Signal { json, .. } = response else {
        unreachable!();
    };
    assert_eq!(json.get("ok").and_then(Value::as_bool), Some(false));
    let error = json.get("error").and_then(Value::as_object).expect("error");
    assert_eq!(
        error.get("code").and_then(Value::as_str),
        Some("not_available")
    );
    let message = error.get("message").and_then(Value::as_str).unwrap_or("");
    assert!(
        message.contains("unavailable") || message.contains("disabled"),
        "{message}"
    );
}

/// Ask for the screen on `conn_id` and return the sidecar's answer.
async fn attach_screen(stream: &mut UnixStream, conn_id: &str) -> Value {
    send_frame(
        stream,
        &Frame::Signal {
            conn_id: conn_id.to_owned(),
            json: json!({"kind": "screen", "attach": true, "request_id": "attach-1"}),
        },
    )
    .await;
    let answer = read_until(
        stream,
        |frame| matches!(frame, Frame::Signal { json, .. } if json["request_id"] == "attach-1"),
    )
    .await;
    let Frame::Signal { json, .. } = answer else {
        unreachable!();
    };
    json
}

#[tokio::test]
async fn screen_attach_needs_a_connection_that_negotiated_video() {
    let (_guard, mut stream) = start_link_with(&["--screen-source", "test-pattern"]).await;
    let _peer = open_peer(&mut stream, "conn-no-video").await;
    let answer = attach_screen(&mut stream, "conn-no-video").await;
    assert_eq!(answer["ok"], false, "{answer}");
    assert_eq!(answer["error"]["code"], "not_available");
    assert_eq!(
        answer["error"]["message"],
        "this connection was set up without screen video"
    );
}

#[tokio::test]
async fn screen_attach_on_an_unknown_connection_is_answered() {
    let (_guard, mut stream) = start_link().await;
    let answer = attach_screen(&mut stream, "conn-gone").await;
    assert_eq!(answer["ok"], false, "{answer}");
    assert_eq!(answer["error"]["code"], "link_unavailable");
}
