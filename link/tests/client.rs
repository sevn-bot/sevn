//! Client mode tests for sevn-link (plan 0068 W1.1, D4).
//!
//! The first tests drive the real `sevn-link` host-mode binary over its
//! Unix socket; the video test drives an in-process str0m answerer.

mod support;

use std::io::{Read, Write};
use std::os::unix::net::{UnixListener, UnixStream};
use std::path::PathBuf;
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicU64, AtomicUsize, Ordering};
use std::sync::mpsc;
use std::sync::{Arc, Condvar, Mutex, Weak};
use std::thread::JoinHandle;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use ed25519_dalek::{Signer, SigningKey, Verifier, VerifyingKey};
use serde_json::{Value, json};
use sevn_link::client::{
    Channel, HandshakeSigner, LinkClient, LinkConfig, LinkListener, LinkState, RelayConfig,
    Signaling, StreamHandle, VideoListener,
};
use sevn_link::handshake::{b64u_encode, sign_challenge, verify_device_auth};
use sevn_link::peer::{PeerCommand, PeerEvent};
use sevn_link::screen::CaptureSource;
use sevn_link::turn::TurnCredentials;
use sevn_link_proto::{Frame, HELLO_VERSION, decode_frame, encode_frame, validate_hello};
use str0m::Candidate;
use str0m::change::SdpOffer;
use str0m::channel::{ChannelConfig, ChannelId, Reliability};
use str0m::format::Codec;
use str0m::media::{MediaKind, MediaTime, Mid};
use str0m::net::{Protocol, Receive};
use str0m::{Event, Input, Output, Rtc};
use support::turn::TestTurnServer;

const RPC: u16 = 0;
const EVENTS: u16 = 1;
const FILES: u16 = 2;

struct ChildGuard(Child);
impl ChildGuard {
    fn kill(&mut self) {
        let _ = self.0.kill();
        let _ = self.0.wait();
    }
}
impl Drop for ChildGuard {
    fn drop(&mut self) {
        self.kill();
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
        "sevn-link-client-test-{}-{nanos}-{seq}.sock",
        std::process::id()
    ))
}

fn write_frame(stream: &mut UnixStream, frame: &Frame) {
    let bytes = encode_frame(frame).expect("encode frame");
    stream.write_all(&bytes).expect("write frame");
    stream.flush().expect("flush frame");
}

fn read_raw(stream: &mut UnixStream) -> Option<Frame> {
    let mut prefix = [0_u8; 4];
    stream.read_exact(&mut prefix).ok()?;
    let len = u32::from_be_bytes(prefix) as usize;
    let mut full = vec![0_u8; 4 + len];
    full[..4].copy_from_slice(&prefix);
    stream.read_exact(&mut full[4..]).ok()?;
    Some(decode_frame(&full).expect("decode frame"))
}

fn start_link() -> (ChildGuard, UnixStream) {
    let path = temp_sock();
    let listener = UnixListener::bind(&path).expect("bind unix listener");
    listener
        .set_nonblocking(true)
        .expect("nonblocking listener");
    let child = Command::new(env!("CARGO_BIN_EXE_sevn-link"))
        .args(["--sock", path.to_str().expect("path"), "--log-json"])
        .stdout(Stdio::null())
        .stderr(Stdio::inherit())
        .spawn()
        .expect("spawn sevn-link");
    let guard = ChildGuard(child);
    let deadline = Instant::now() + Duration::from_secs(5);
    let stream = loop {
        match listener.accept() {
            Ok((stream, _)) => break stream,
            Err(err) if err.kind() == std::io::ErrorKind::WouldBlock => {
                assert!(Instant::now() < deadline, "accept timed out");
                std::thread::sleep(Duration::from_millis(5));
            }
            Err(err) => panic!("accept failed: {err}"),
        }
    };
    stream
        .set_nonblocking(false)
        .expect("blocking client stream");
    let mut stream = stream;
    let hello = read_raw(&mut stream).expect("read server hello");
    assert_eq!(validate_hello(&hello), Ok(HELLO_VERSION));
    write_frame(
        &mut stream,
        &Frame::Hello {
            version: HELLO_VERSION,
        },
    );
    let _ = std::fs::remove_file(&path);
    (guard, stream)
}

#[derive(Clone, Debug, PartialEq)]
enum Recorded {
    Open(Channel),
    Text(Channel, String),
    Binary(Channel, Vec<u8>),
    Close(u16, String),
    State(LinkState),
}

#[derive(Clone, Default)]
struct Recorder {
    inner: Arc<(Mutex<Vec<Recorded>>, Condvar)>,
}

impl Recorder {
    fn new() -> Self {
        Self::default()
    }

    fn push(&self, event: Recorded) {
        let (lock, condvar) = &*self.inner;
        lock.lock().expect("recorder").push(event);
        condvar.notify_all();
    }

    fn events(&self) -> Vec<Recorded> {
        self.inner.0.lock().expect("recorder").clone()
    }

    fn wait_for(&self, timeout: Duration, pred: impl Fn(&[Recorded]) -> bool) -> bool {
        let deadline = Instant::now() + timeout;
        let (lock, condvar) = &*self.inner;
        let mut guard = lock.lock().expect("recorder");
        loop {
            if pred(&guard) {
                return true;
            }
            let Some(left) = deadline.checked_duration_since(Instant::now()) else {
                return false;
            };
            let (next, result) = condvar.wait_timeout(guard, left).expect("wait");
            guard = next;
            if result.timed_out() && !pred(&guard) {
                return false;
            }
        }
    }
}

impl LinkListener for Recorder {
    fn on_open(&self, channel: Channel) {
        self.push(Recorded::Open(channel));
    }

    fn on_text(&self, channel: Channel, text: String) {
        self.push(Recorded::Text(channel, text));
    }

    fn on_binary(&self, channel: Channel, bytes: Vec<u8>) {
        self.push(Recorded::Binary(channel, bytes));
    }

    fn on_close(&self, code: u16, reason: String) {
        self.push(Recorded::Close(code, reason));
    }

    fn on_state(&self, state: LinkState) {
        self.push(Recorded::State(state));
    }
}

struct NoopSigner {
    calls: Arc<AtomicUsize>,
}

impl HandshakeSigner for NoopSigner {
    fn sign(&self, payload: Vec<u8>) -> Vec<u8> {
        self.calls.fetch_add(1, Ordering::SeqCst);
        payload
    }

    fn verify_host(&self, _payload: Vec<u8>, _sig: Vec<u8>) -> bool {
        self.calls.fetch_add(1, Ordering::SeqCst);
        false
    }
}

#[derive(Default)]
struct FrameQueue {
    inner: Mutex<Vec<Frame>>,
    condvar: Condvar,
}

impl FrameQueue {
    fn push(&self, frame: Frame) {
        self.inner.lock().expect("frame queue").push(frame);
        self.condvar.notify_all();
    }

    fn wait_for(&self, timeout: Duration, pred: impl Fn(&Frame) -> bool) -> Option<Frame> {
        let deadline = Instant::now() + timeout;
        let mut guard = self.inner.lock().expect("frame queue");
        loop {
            if let Some(found) = guard.iter().find(|frame| pred(frame)) {
                return Some(found.clone());
            }
            let left = deadline.checked_duration_since(Instant::now())?;
            let (next, result) = self.condvar.wait_timeout(guard, left).expect("wait");
            guard = next;
            if result.timed_out() {
                if let Some(found) = guard.iter().find(|frame| pred(frame)) {
                    return Some(found.clone());
                }
                return None;
            }
        }
    }
}

struct SocketSignal {
    conn_id: String,
    writer: Arc<Mutex<UnixStream>>,
    offers: Arc<Mutex<Vec<String>>>,
    candidates: Arc<Mutex<Vec<String>>>,
}

impl Signaling for SocketSignal {
    fn send_offer(&self, sdp: String) {
        self.offers.lock().expect("offers").push(sdp.clone());
        write_frame(
            &mut self.writer.lock().expect("writer"),
            &Frame::Signal {
                conn_id: self.conn_id.clone(),
                json: json!({"kind": "offer", "sdp": sdp}),
            },
        );
    }

    fn send_candidate(&self, candidate: String) {
        self.candidates
            .lock()
            .expect("candidates")
            .push(candidate.clone());
        write_frame(
            &mut self.writer.lock().expect("writer"),
            &Frame::Signal {
                conn_id: self.conn_id.clone(),
                json: json!({"kind": "candidate", "candidate": candidate}),
            },
        );
    }
}

fn spawn_reader(
    mut stream: UnixStream,
    client: Weak<LinkClient>,
    frames: Arc<FrameQueue>,
    conn_id: String,
) -> JoinHandle<()> {
    std::thread::spawn(move || {
        while let Some(frame) = read_raw(&mut stream) {
            if let Frame::Signal {
                conn_id: ref id,
                ref json,
            } = frame
                && id == &conn_id
                && json.get("kind").and_then(Value::as_str) == Some("answer")
            {
                let sdp = json
                    .get("sdp")
                    .and_then(Value::as_str)
                    .unwrap_or_default()
                    .to_owned();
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
                if let Some(client) = client.upgrade() {
                    client.on_answer(sdp, candidates);
                }
            }
            frames.push(frame);
        }
    })
}

struct ClientSession {
    guard: ChildGuard,
    client: Arc<LinkClient>,
    listener: Recorder,
    frames: Arc<FrameQueue>,
    writer: Arc<Mutex<UnixStream>>,
    offers: Arc<Mutex<Vec<String>>>,
    candidates: Arc<Mutex<Vec<String>>>,
    signer_calls: Arc<AtomicUsize>,
    conn_id: String,
    reader: Option<JoinHandle<()>>,
}

impl ClientSession {
    fn connect() -> Self {
        let (guard, stream) = start_link();
        let conn_id = "conn-client".to_owned();
        let listener = Recorder::new();
        let frames = Arc::new(FrameQueue::default());
        let writer = Arc::new(Mutex::new(stream.try_clone().expect("clone writer")));
        let reader_stream = stream.try_clone().expect("clone reader");
        let offers = Arc::new(Mutex::new(Vec::new()));
        let candidates = Arc::new(Mutex::new(Vec::new()));
        let signer_calls = Arc::new(AtomicUsize::new(0));
        let client = Arc::new(LinkClient::new(LinkConfig {
            client_name: "client-tests".to_owned(),
            relay: None,
            connect_timeout: None,
        }));
        client.set_listener(Arc::new(listener.clone()));
        let reader = spawn_reader(
            reader_stream,
            Arc::downgrade(&client),
            Arc::clone(&frames),
            conn_id.clone(),
        );
        let signaling = Arc::new(SocketSignal {
            conn_id: conn_id.clone(),
            writer: Arc::clone(&writer),
            offers: Arc::clone(&offers),
            candidates: Arc::clone(&candidates),
        });
        let signer = Arc::new(NoopSigner {
            calls: Arc::clone(&signer_calls),
        });
        client.connect(signaling, signer).expect("connect");
        Self {
            guard,
            client,
            listener,
            frames,
            writer,
            offers,
            candidates,
            signer_calls,
            conn_id,
            reader: Some(reader),
        }
    }

    fn send_host(&self, frame: Frame) {
        write_frame(&mut self.writer.lock().expect("writer"), &frame);
    }

    fn wait_connected(&self) {
        let connected = self.listener.wait_for(Duration::from_secs(10), |events| {
            let state = events.contains(&Recorded::State(LinkState::Connected));
            let opened: Vec<String> = events
                .iter()
                .filter_map(|event| match event {
                    Recorded::Open(channel) => Some(channel_label(channel)),
                    _ => None,
                })
                .collect();
            state
                && ["rpc", "events", "files"]
                    .iter()
                    .all(|label| opened.iter().any(|item| item == label))
        });
        assert!(
            connected,
            "client did not connect; events: {:?}",
            self.listener.events()
        );
    }
}

impl Drop for ClientSession {
    fn drop(&mut self) {
        self.client.close();
        self.guard.kill();
        if let Some(reader) = self.reader.take() {
            let _ = reader.join();
        }
    }
}

fn channel_label(channel: &Channel) -> String {
    match channel {
        Channel::Rpc => "rpc".to_owned(),
        Channel::Events => "events".to_owned(),
        Channel::Files => "files".to_owned(),
        Channel::Stream(handle) => format!("stream:{}", handle.id),
    }
}

#[test]
fn client_offer_host_answer_opens_channels() {
    let session = ClientSession::connect();
    session.wait_connected();

    let offers = session.offers.lock().expect("offers").clone();
    assert_eq!(offers.len(), 1, "client must send one offer");
    assert!(offers[0].contains("v=0"), "offer is not SDP: {}", offers[0]);
    assert!(
        offers[0].contains("m=application"),
        "offer has no data channel m-line"
    );
    assert!(
        !session.candidates.lock().expect("candidates").is_empty(),
        "client must trickle at least one host candidate"
    );

    let mut opened: Vec<String> = session
        .listener
        .events()
        .iter()
        .filter_map(|event| match event {
            Recorded::Open(channel) => Some(channel_label(channel)),
            _ => None,
        })
        .collect();
    opened.sort();
    assert_eq!(opened, vec!["events", "files", "rpc"]);

    let open = session
        .frames
        .wait_for(Duration::from_secs(5), |frame| {
            matches!(frame, Frame::ConnOpen { .. })
        })
        .expect("host did not report conn.open");
    match open {
        Frame::ConnOpen {
            conn_id, transport, ..
        } => {
            assert_eq!(conn_id, session.conn_id);
            assert_eq!(transport, "webrtc");
        }
        _ => unreachable!(),
    }
    assert_eq!(
        session.signer_calls.load(Ordering::SeqCst),
        0,
        "local connections do not invoke the handshake signer"
    );
}

#[test]
fn client_receives_text_and_binary_in_order() {
    let session = ClientSession::connect();
    session.wait_connected();

    let rpc_texts: Vec<String> = (0..3)
        .map(|index| json!({"t": "res", "id": index.to_string(), "r": {}}).to_string())
        .collect();
    let event_text = json!({"t": "evt", "s": 7, "k": "system.ping", "d": {}}).to_string();
    let blob_a = vec![0_u8, 1, 2, 3, 250, 255];
    let blob_b: Vec<u8> = (0..4096).map(|index| (index % 251) as u8).collect();
    for text in &rpc_texts {
        session.send_host(Frame::ConnText {
            conn_id: session.conn_id.clone(),
            text: text.clone(),
        });
    }
    session.send_host(Frame::ConnText {
        conn_id: session.conn_id.clone(),
        text: event_text.clone(),
    });
    session.send_host(Frame::ConnBinary {
        conn_id: session.conn_id.clone(),
        bytes: blob_a.clone(),
        channel: None,
    });
    session.send_host(Frame::ConnBinary {
        conn_id: session.conn_id.clone(),
        bytes: blob_b.clone(),
        channel: None,
    });

    let received_in_order = session
        .listener
        .wait_for(Duration::from_secs(10), |events| {
            let rpc: Vec<&str> = events
                .iter()
                .filter_map(|event| match event {
                    Recorded::Text(Channel::Rpc, text) => Some(text.as_str()),
                    _ => None,
                })
                .collect();
            let evt = events.iter().any(|event| {
            matches!(event, Recorded::Text(Channel::Events, text) if text == &event_text)
        });
            let binaries: Vec<&[u8]> = events
                .iter()
                .filter_map(|event| match event {
                    Recorded::Binary(Channel::Files, bytes) => Some(bytes.as_slice()),
                    _ => None,
                })
                .collect();
            rpc == rpc_texts.iter().map(String::as_str).collect::<Vec<_>>()
                && evt
                && binaries == vec![blob_a.as_slice(), blob_b.as_slice()]
        });
    assert!(
        received_in_order,
        "client callbacks out of order or missing: {:?}",
        session.listener.events()
    );

    session.client.send_text(Channel::Rpc, rpc_texts[0].clone());
    session.client.send_text(Channel::Rpc, rpc_texts[1].clone());
    session
        .client
        .send_text(Channel::Events, event_text.clone());
    session.client.send_binary(Channel::Files, blob_a.clone());
    session.client.send_binary(Channel::Files, blob_b.clone());

    let rpc_one = session
        .frames
        .wait_for(
            Duration::from_secs(5),
            |frame| matches!(frame, Frame::ConnText { text, .. } if text == &rpc_texts[0]),
        )
        .expect("host did not receive first rpc text");
    let rpc_two = session
        .frames
        .wait_for(
            Duration::from_secs(5),
            |frame| matches!(frame, Frame::ConnText { text, .. } if text == &rpc_texts[1]),
        )
        .expect("host did not receive second rpc text");
    let event_arrived = session
        .frames
        .wait_for(
            Duration::from_secs(5),
            |frame| matches!(frame, Frame::ConnText { text, .. } if text == &event_text),
        )
        .is_some();
    assert!(event_arrived, "host did not receive events text");
    let all = session.frames.inner.lock().expect("frame queue").clone();
    let first_index = |wanted: &str| {
        all.iter()
            .position(|frame| matches!(frame, Frame::ConnText { text, .. } if text == wanted))
    };
    assert!(
        first_index(&rpc_texts[0]) < first_index(&rpc_texts[1]),
        "rpc texts were reordered"
    );
    assert!(matches!(rpc_one, Frame::ConnText { .. }));
    assert!(matches!(rpc_two, Frame::ConnText { .. }));

    let binary_one = session
        .frames
        .wait_for(Duration::from_secs(5), |frame| {
            matches!(frame, Frame::ConnBinary { bytes, channel: None, .. } if bytes == &blob_a)
        })
        .is_some();
    let binary_two = session
        .frames
        .wait_for(Duration::from_secs(5), |frame| {
            matches!(frame, Frame::ConnBinary { bytes, channel: None, .. } if bytes == &blob_b)
        })
        .is_some();
    assert!(binary_one && binary_two, "host did not receive files blobs");
    let all = session.frames.inner.lock().expect("frame queue").clone();
    let first_binary = |wanted: &[u8]| {
        all.iter().position(
            |frame| matches!(frame, Frame::ConnBinary { bytes, .. } if bytes.as_slice() == wanted),
        )
    };
    assert!(
        first_binary(&blob_a) < first_binary(&blob_b),
        "files blobs were reordered"
    );
}

#[test]
fn client_open_stream_roundtrip() {
    let session = ClientSession::connect();
    session.wait_connected();

    let handle = session.client.open_stream("s1".to_owned());
    assert_eq!(
        handle,
        StreamHandle {
            id: "s1".to_owned()
        }
    );
    session
        .client
        .send_binary(Channel::Stream(handle.clone()), b"client-stream".to_vec());

    let host_received = session
        .frames
        .wait_for(Duration::from_secs(10), |frame| {
            matches!(
                frame,
                Frame::ConnBinary { bytes, channel: Some(label), .. }
                    if label.as_str() == "stream:s1" && bytes.as_slice() == b"client-stream"
            )
        })
        .is_some();
    assert!(host_received, "host did not receive stream:s1 binary");

    session.send_host(Frame::ConnBinary {
        conn_id: session.conn_id.clone(),
        bytes: b"host-stream".to_vec(),
        channel: Some("stream:s1".to_owned()),
    });
    let client_received = session
        .listener
        .wait_for(Duration::from_secs(10), |events| {
            events.iter().any(|event| {
                matches!(
                    event,
                    Recorded::Binary(Channel::Stream(handle), bytes)
                        if handle.id == "s1" && bytes.as_slice() == b"host-stream"
                )
            })
        });
    assert!(
        client_received,
        "client did not receive stream:s1 binary: {:?}",
        session.listener.events()
    );
    assert!(
        session.listener.events().iter().any(|event| {
            matches!(event, Recorded::Open(Channel::Stream(handle)) if handle.id == "s1")
        }),
        "client did not report the stream channel open"
    );

    let close_text =
        json!({"t": "stream.close", "stream_id": "s1", "reason": "complete"}).to_string();
    session.send_host(Frame::ConnText {
        conn_id: session.conn_id.clone(),
        text: close_text.clone(),
    });
    let saw_close = session.listener.wait_for(Duration::from_secs(5), |events| {
        events
            .iter()
            .any(|event| matches!(event, Recorded::Text(Channel::Rpc, text) if text == &close_text))
    });
    assert!(saw_close, "client did not see stream.close text");

    // Reopen immediately: the old channel's ChannelClose may still be in flight.
    let reopened = session.client.open_stream("s1".to_owned());
    session
        .client
        .send_binary(Channel::Stream(reopened), b"again".to_vec());
    assert!(
        session
            .frames
            .wait_for(Duration::from_secs(10), |frame| {
                matches!(
                    frame,
                    Frame::ConnBinary { bytes, channel: Some(label), .. }
                        if label.as_str() == "stream:s1" && bytes.as_slice() == b"again"
                )
            })
            .is_some(),
        "host did not receive reopened stream:s1 binary"
    );

    // The link outlives its streams after the late close event arrives.
    session
        .client
        .send_text(Channel::Rpc, "still-here".to_owned());
    assert!(
        session
            .frames
            .wait_for(Duration::from_secs(5), |frame| {
                matches!(frame, Frame::ConnText { text, .. } if text.as_str() == "still-here")
            })
            .is_some(),
        "the link closed with the stream"
    );
}

#[derive(Clone, Debug)]
struct VideoFrame {
    nal_units: Vec<u8>,
    timestamp_us: u64,
    keyframe: bool,
}

#[derive(Clone, Default)]
struct VideoRecorder {
    inner: Arc<(Mutex<Vec<VideoFrame>>, Condvar)>,
}

impl VideoRecorder {
    fn frames(&self) -> Vec<VideoFrame> {
        self.inner.0.lock().expect("video recorder").clone()
    }

    fn wait_for(&self, timeout: Duration, count: usize) -> bool {
        let deadline = Instant::now() + timeout;
        let (lock, condvar) = &*self.inner;
        let mut guard = lock.lock().expect("video recorder");
        while guard.len() < count {
            let Some(left) = deadline.checked_duration_since(Instant::now()) else {
                return false;
            };
            let (next, result) = condvar.wait_timeout(guard, left).expect("wait");
            guard = next;
            if result.timed_out() && guard.len() < count {
                return false;
            }
        }
        true
    }
}

impl VideoListener for VideoRecorder {
    fn on_frame(&self, nal_units: Vec<u8>, timestamp_us: u64, keyframe: bool) {
        let (lock, condvar) = &*self.inner;
        lock.lock().expect("video recorder").push(VideoFrame {
            nal_units,
            timestamp_us,
            keyframe,
        });
        condvar.notify_all();
    }
}

struct CaptureSignal {
    offer_tx: mpsc::Sender<String>,
    candidates: Arc<Mutex<Vec<String>>>,
}

impl Signaling for CaptureSignal {
    fn send_offer(&self, sdp: String) {
        let _ = self.offer_tx.send(sdp);
    }

    fn send_candidate(&self, candidate: String) {
        self.candidates.lock().expect("candidates").push(candidate);
    }
}

fn annexb(nals: &[&[u8]]) -> Vec<u8> {
    let mut out = Vec::new();
    for nal in nals {
        out.extend_from_slice(&[0, 0, 0, 1]);
        out.extend_from_slice(nal);
    }
    out
}

fn test_video_frames() -> Vec<Vec<u8>> {
    let sps: Vec<u8> = vec![0x67, 0x42, 0xe0, 0x1f, 0xaa, 0xbb, 0xcc, 0xdd];
    let pps: Vec<u8> = vec![0x68, 0xce, 0x3c, 0x80];
    let mut idr: Vec<u8> = vec![0x65];
    idr.extend((0..3000).map(|index| ((index % 250) + 1) as u8));
    let mut p1: Vec<u8> = vec![0x41];
    p1.extend((0..500).map(|index| ((index % 240) + 2) as u8));
    let mut p2: Vec<u8> = vec![0x41];
    p2.extend((0..2500).map(|index| ((index % 200) + 3) as u8));
    vec![annexb(&[&sps, &pps, &idr]), annexb(&[&p1]), annexb(&[&p2])]
}

fn host_channel_config(id: u16, label: &str) -> ChannelConfig {
    ChannelConfig {
        label: label.to_owned(),
        ordered: true,
        reliability: Reliability::Reliable,
        negotiated: Some(id),
        protocol: String::new(),
    }
}

#[test]
fn client_receives_h264_nal_units_with_timestamps() {
    let frames = test_video_frames();
    let listener = Recorder::new();
    let video = VideoRecorder::default();
    let client = Arc::new(LinkClient::new(LinkConfig {
        client_name: "video-test".to_owned(),
        relay: None,
        connect_timeout: None,
    }));
    client.set_listener(Arc::new(listener.clone()));
    client.start_video(Arc::new(video.clone()));

    let (offer_tx, offer_rx) = mpsc::channel();
    let candidates = Arc::new(Mutex::new(Vec::new()));
    let signaling = Arc::new(CaptureSignal {
        offer_tx,
        candidates: Arc::clone(&candidates),
    });
    let signer = Arc::new(NoopSigner {
        calls: Arc::new(AtomicUsize::new(0)),
    });
    client.connect(signaling, signer).expect("connect");
    let offer_sdp = offer_rx
        .recv_timeout(Duration::from_secs(5))
        .expect("client offer");
    assert!(
        offer_sdp.contains("m=video"),
        "video offer has no video m-line:\n{offer_sdp}"
    );
    assert!(
        offer_sdp.contains("42e01f"),
        "video offer does not advertise constrained baseline:\n{offer_sdp}"
    );

    let sock = std::net::UdpSocket::bind("127.0.0.1:0").expect("bind host udp");
    sock.set_nonblocking(true).expect("nonblocking host udp");
    let local_addr = sock.local_addr().expect("local address");
    let mut builder = Rtc::builder()
        .set_sctp_max_buffered_amount(4 * 1024 * 1024)
        .clear_codecs();
    builder
        .codec_config()
        .add_h264(108.into(), Some(109.into()), true, 0x0042_e01f);
    let mut rtc = builder.build(Instant::now());
    let host_candidate = Candidate::host(local_addr, "udp").expect("host candidate");
    let host_candidate_sdp = rtc
        .add_local_candidate(host_candidate)
        .map(|candidate| candidate.to_sdp_string())
        .expect("local candidate accepted");

    let offer = SdpOffer::from_sdp_string(&offer_sdp).expect("parse offer");
    let answer = rtc.sdp_api().accept_offer(offer).expect("accept offer");
    let mut host_channels: Vec<(u16, String, ChannelId, bool)> = Vec::new();
    for (id, label) in [(RPC, "rpc"), (EVENTS, "events"), (FILES, "files")] {
        let channel_id = rtc
            .direct_api()
            .create_data_channel(host_channel_config(id, label));
        host_channels.push((id, label.to_owned(), channel_id, false));
    }
    client.on_answer(answer.to_sdp_string(), vec![host_candidate_sdp]);
    for candidate in candidates.lock().expect("candidates").iter() {
        let line = candidate.trim().trim_start_matches("a=");
        if let Ok(parsed) = Candidate::from_sdp_string(line) {
            rtc.add_remote_candidate(parsed);
        }
    }

    let mut video_mid: Option<Mid> = None;
    let mut sent = 0_usize;
    let mut last_send = Instant::now() - Duration::from_millis(50);
    let deadline = Instant::now() + Duration::from_secs(20);
    let mut buf = [0_u8; 16 * 1024];
    while Instant::now() < deadline && video.frames().len() < frames.len() {
        let _ = rtc.handle_input(Input::Timeout(Instant::now()));
        loop {
            match rtc.poll_output().expect("poll output") {
                Output::Timeout(_) => break,
                Output::Transmit(transmit) => {
                    let _ = sock.send_to(&transmit.contents, transmit.destination);
                }
                Output::Event(event) => match event {
                    Event::ChannelOpen(id, _) => {
                        if let Some(channel) =
                            host_channels.iter_mut().find(|channel| channel.2 == id)
                        {
                            channel.3 = true;
                        }
                    }
                    Event::MediaAdded(added) if added.kind == MediaKind::Video => {
                        video_mid = Some(added.mid);
                    }
                    _ => {}
                },
            }
        }
        loop {
            match sock.recv_from(&mut buf) {
                Ok((size, source)) => {
                    if let Ok(received) =
                        Receive::new(Protocol::Udp, source, local_addr, &buf[..size])
                    {
                        let _ = rtc.handle_input(Input::Receive(Instant::now(), received));
                    }
                }
                Err(err) if err.kind() == std::io::ErrorKind::WouldBlock => break,
                Err(_) => break,
            }
        }
        if let Some(mid) = video_mid
            && sent < frames.len()
            && rtc.is_connected()
            && host_channels.iter().all(|channel| channel.3)
            && last_send.elapsed() >= Duration::from_millis(20)
        {
            let pt = {
                let writer = rtc.writer(mid).expect("video writer");
                writer
                    .payload_params()
                    .find(|params| {
                        let spec = params.spec();
                        spec.codec == Codec::H264
                            && spec.format.profile_level_id == Some(0x0042_e01f)
                            && spec.format.packetization_mode == Some(1)
                    })
                    .map(|params| params.pt())
                    .expect("negotiated H264 payload type")
            };
            let timestamp = 900_000 + (sent as u64) * 3_000;
            rtc.writer(mid)
                .expect("video writer")
                .write(
                    pt,
                    Instant::now(),
                    MediaTime::from_90khz(timestamp),
                    frames[sent].clone(),
                )
                .expect("write video frame");
            sent += 1;
            last_send = Instant::now();
        }
        std::thread::sleep(Duration::from_millis(2));
    }
    assert_eq!(sent, frames.len(), "host did not send every frame");
    assert!(
        video.wait_for(Duration::from_secs(5), frames.len()),
        "client received {} of {} frames: {:?}",
        video.frames().len(),
        frames.len(),
        video.frames()
    );
    let received = video.frames();
    assert_eq!(received.len(), frames.len());
    assert_eq!(received[0].nal_units, frames[0], "first access unit");
    assert!(received[0].keyframe, "first frame is an IDR keyframe");
    assert_eq!(received[0].timestamp_us, 0);
    assert_eq!(received[1].nal_units, frames[1], "second access unit");
    assert!(!received[1].keyframe, "second frame is not a keyframe");
    assert_eq!(received[1].timestamp_us, 33_333);
    assert_eq!(received[2].nal_units, frames[2], "third access unit");
    assert!(!received[2].keyframe, "third frame is not a keyframe");
    assert_eq!(received[2].timestamp_us, 66_666);

    client.close();
}

#[test]
fn close_propagates() {
    let session = ClientSession::connect();
    session.wait_connected();
    session.client.close();
    assert!(
        session
            .listener
            .wait_for(Duration::from_secs(10), |events| {
                events
                    .iter()
                    .any(|event| matches!(event, Recorded::Close(1000, _)))
                    && events.contains(&Recorded::State(LinkState::Closed))
            }),
        "client did not report close: {:?}",
        session.listener.events()
    );
    assert!(
        session
            .frames
            .wait_for(Duration::from_secs(10), |frame| {
                matches!(frame, Frame::ConnClose { conn_id, .. } if *conn_id == session.conn_id)
            })
            .is_some(),
        "host did not observe the client closing"
    );
    drop(session);

    let session = ClientSession::connect();
    session.wait_connected();
    session.send_host(Frame::ConnClose {
        conn_id: session.conn_id.clone(),
        code: 1000,
        reason: "closed".to_owned(),
    });
    assert!(
        session
            .listener
            .wait_for(Duration::from_secs(10), |events| {
                events
                    .iter()
                    .any(|event| matches!(event, Recorded::Close(1000, _)))
                    && events.contains(&Recorded::State(LinkState::Closed))
            }),
        "client did not observe the host closing: {:?}",
        session.listener.events()
    );
}

#[test]
fn messages_are_sent_without_waiting_for_the_idle_timer() {
    let session = ClientSession::connect();
    session.wait_connected();
    let mut to_host = Vec::new();
    let mut to_client = Vec::new();
    for index in 0..20 {
        // Let both peers go idle, so nothing else wakes their loops.
        std::thread::sleep(Duration::from_millis(30));
        let text = json!({"t": "req", "id": format!("up-{index}"), "m": "x", "p": {}}).to_string();
        let sent = Instant::now();
        session.client.send_text(Channel::Rpc, text.clone());
        session
            .frames
            .wait_for(
                Duration::from_secs(5),
                |frame| matches!(frame, Frame::ConnText { text: got, .. } if got == &text),
            )
            .expect("host did not receive the request");
        to_host.push(sent.elapsed());

        std::thread::sleep(Duration::from_millis(30));
        let text = json!({"t": "res", "id": format!("down-{index}"), "r": {}}).to_string();
        let sent = Instant::now();
        session.send_host(Frame::ConnText {
            conn_id: session.conn_id.clone(),
            text: text.clone(),
        });
        assert!(
            session.listener.wait_for(Duration::from_secs(5), |events| {
                events.contains(&Recorded::Text(Channel::Rpc, text.clone()))
            }),
            "client did not receive the response"
        );
        to_client.push(sent.elapsed());
    }
    to_host.sort();
    to_client.sort();
    assert!(
        to_host[10] < Duration::from_millis(50) && to_client[10] < Duration::from_millis(50),
        "messages waited for the idle timer: to host {:?}, to client {:?}",
        to_host[10],
        to_client[10]
    );
}

struct RelayTestSigner {
    host_pubkey: VerifyingKey,
    device_key: SigningKey,
}

impl HandshakeSigner for RelayTestSigner {
    fn sign(&self, payload: Vec<u8>) -> Vec<u8> {
        self.device_key.sign(&payload).to_bytes().to_vec()
    }

    fn verify_host(&self, payload: Vec<u8>, sig: Vec<u8>) -> bool {
        let Ok(signature) = ed25519_dalek::Signature::from_slice(&sig) else {
            return false;
        };
        self.host_pubkey.verify(&payload, &signature).is_ok()
    }
}

struct RelaySignal {
    offer_tx: tokio::sync::mpsc::UnboundedSender<String>,
    candidate_tx: tokio::sync::mpsc::UnboundedSender<String>,
    offers: Arc<Mutex<Vec<String>>>,
    candidates: Arc<Mutex<Vec<String>>>,
}

impl Signaling for RelaySignal {
    fn send_offer(&self, sdp: String) {
        self.offers.lock().expect("offers").push(sdp.clone());
        let _ = self.offer_tx.send(sdp);
    }

    fn send_candidate(&self, candidate: String) {
        self.candidates
            .lock()
            .expect("candidates")
            .push(candidate.clone());
        let _ = self.candidate_tx.send(candidate);
    }
}

struct RelayOutcome {
    events: Vec<Recorded>,
    offer_sdp: String,
    client_candidates: Vec<String>,
    host_candidates: Vec<String>,
    host_verified_auth: bool,
    host_saw_client_text: bool,
    host_saw_client_binary: bool,
    host_saw_hello: bool,
}

const RELAY_HOST_ID: &str = "host_relay";
const RELAY_DEVICE_ID: &str = "dev_relay";

async fn run_relay_session(
    turn: &TestTurnServer,
    wrong_host_key: bool,
    exchange: bool,
) -> RelayOutcome {
    let host_seed = [31_u8; 32];
    let wrong_seed = [99_u8; 32];
    let device_seed = [47_u8; 32];
    let host_key = SigningKey::from_bytes(&host_seed);
    let host_pubkey = VerifyingKey::from(&host_key);
    let device_key = SigningKey::from_bytes(&device_seed);
    let device_pubkey = VerifyingKey::from(&device_key).to_bytes();

    let client_credentials = turn.credentials("client-user", "client-pass");
    let host_credentials = turn.credentials("host-user", "host-pass");
    let listener = Recorder::new();
    let client = Arc::new(LinkClient::new(LinkConfig {
        client_name: "relay-test".to_owned(),
        relay: Some(RelayConfig {
            host_id: RELAY_HOST_ID.to_owned(),
            device_id: RELAY_DEVICE_ID.to_owned(),
            credentials: client_credentials,
        }),
        connect_timeout: None,
    }));
    client.set_listener(Arc::new(listener.clone()));
    let (offer_tx, mut offer_rx) = tokio::sync::mpsc::unbounded_channel();
    let (candidate_tx, mut candidate_rx) = tokio::sync::mpsc::unbounded_channel();
    let offers = Arc::new(Mutex::new(Vec::new()));
    let candidates = Arc::new(Mutex::new(Vec::new()));
    let signaling = Arc::new(RelaySignal {
        offer_tx,
        candidate_tx,
        offers: Arc::clone(&offers),
        candidates: Arc::clone(&candidates),
    });
    let signer = Arc::new(RelayTestSigner {
        host_pubkey,
        device_key,
    });
    client
        .connect(signaling, signer)
        .expect("client connect starts");

    let offer_sdp = tokio::time::timeout(Duration::from_secs(5), offer_rx.recv())
        .await
        .expect("offer timeout")
        .expect("offer");

    let (host_cmd_tx, host_cmd_rx) = tokio::sync::mpsc::channel(64);
    let (host_event_tx, mut host_event_rx) = tokio::sync::mpsc::channel(256);
    let host_task = sevn_link::peer::spawn(
        "relay-peer".to_owned(),
        json!({"kind": "offer", "sdp": offer_sdp}),
        host_cmd_rx,
        host_event_tx,
        Some(CaptureSource::Disabled),
        Some(host_credentials),
    );

    let host_text = "host-rpc-text";
    let host_binary = vec![9_u8, 8, 7, 6, 5];
    let client_text = "client-rpc-text";
    let client_binary = vec![1_u8, 2, 3, 4, 250];
    let mut host_fps: Option<(String, String)> = None;
    let challenge_nonce = [7_u8; 32];
    let mut challenge_sent = false;
    let mut host_verified_auth = false;
    let mut host_saw_client_text = false;
    let mut host_saw_client_binary = false;
    let mut host_saw_hello = false;
    let mut sent_host_messages = false;
    let mut host_candidates = Vec::new();

    let deadline = Instant::now() + Duration::from_secs(20);
    while Instant::now() < deadline {
        let events = listener.events();
        let closed_unauthorized = events
            .iter()
            .any(|event| matches!(event, Recorded::Close(4001, _)))
            || (events.contains(&Recorded::State(LinkState::Closed))
                && !events.contains(&Recorded::State(LinkState::Connected)));
        if wrong_host_key && closed_unauthorized {
            break;
        }
        if exchange
            && events.contains(&Recorded::State(LinkState::Connected))
            && host_verified_auth
            && host_saw_client_text
            && host_saw_client_binary
            && events.iter().any(|event| matches!(event, Recorded::Text(Channel::Rpc, text) if text == host_text))
            && events.iter().any(|event| matches!(event, Recorded::Binary(Channel::Files, bytes) if bytes == &host_binary))
            && sent_host_messages
        {
            break;
        }
        tokio::select! {
            Some(candidate) = candidate_rx.recv() => {
                let _ = host_cmd_tx
                    .send(PeerCommand::Signal(json!({
                        "kind": "candidate",
                        "candidate": candidate,
                        "sdp_mid": "0",
                        "sdp_mline_index": 0,
                    })))
                    .await;
            }
            Some(envelope) = host_event_rx.recv() => {
                match envelope.event {
                    PeerEvent::Signal(value) if value["kind"] == "answer" => {
                        let sdp = value["sdp"].as_str().expect("answer sdp").to_owned();
                        let candidates = value["candidates"]
                            .as_array()
                            .cloned()
                            .unwrap_or_default();
                        let lines: Vec<String> = candidates
                            .into_iter()
                            .filter_map(|item| item.as_str().map(str::to_owned))
                            .collect();
                        host_candidates.extend(lines.iter().cloned());
                        client.on_answer(sdp, lines);
                    }
                    PeerEvent::Signal(value) if value["kind"] == "candidate" => {
                        if let Some(line) = value["candidate"].as_str() {
                            host_candidates.push(line.to_owned());
                            client.on_candidate(line.to_owned());
                        }
                    }
                    PeerEvent::Open { client_fp, host_fp } => {
                        if let (Some(client_fp), Some(host_fp)) = (client_fp, host_fp) {
                            host_fps = Some((client_fp, host_fp));
                        }
                    }
                    PeerEvent::Text { text } => {
                        if text == client_text {
                            host_saw_client_text = true;
                            continue;
                        }
                        let Ok(frame) = serde_json::from_str::<Value>(&text) else {
                            continue;
                        };
                        match frame.get("t").and_then(Value::as_str) {
                            Some("hello") => {
                                host_saw_hello = frame.get("device").and_then(Value::as_str)
                                    == Some(RELAY_DEVICE_ID);
                                let (client_fp, host_fp) = host_fps
                                    .clone()
                                    .expect("DTLS fingerprints before challenge");
                                let sign_seed = if wrong_host_key { &wrong_seed } else { &host_seed };
                                let signature = sign_challenge(
                                    sign_seed,
                                    &challenge_nonce,
                                    &client_fp,
                                    &host_fp,
                                )
                                .expect("sign challenge");
                                let challenge = json!({
                                    "t": "challenge",
                                    "nonce": b64u_encode(&challenge_nonce),
                                    "host": RELAY_HOST_ID,
                                    "host_sig": signature,
                                });
                                let _ = host_cmd_tx
                                    .send(PeerCommand::Text { text: challenge.to_string() })
                                    .await;
                                challenge_sent = true;
                            }
                            Some("auth") => {
                                assert!(challenge_sent);
                                let (client_fp, host_fp) = host_fps
                                    .clone()
                                    .expect("DTLS fingerprints for auth");
                                let signature = frame
                                    .get("device_sig")
                                    .and_then(Value::as_str)
                                    .expect("device_sig");
                                verify_device_auth(
                                    &device_pubkey,
                                    &challenge_nonce,
                                    &host_fp,
                                    &client_fp,
                                    signature,
                                )
                                .expect("client auth verifies");
                                host_verified_auth = true;
                                let welcome = json!({
                                    "t": "welcome",
                                    "proto": 1,
                                    "host_seq": 0,
                                    "caps": [],
                                });
                                let _ = host_cmd_tx
                                    .send(PeerCommand::Text { text: welcome.to_string() })
                                    .await;
                            }
                            _ => {}
                        }
                    }
                    PeerEvent::Binary { channel: None, bytes } if bytes == client_binary => {
                        host_saw_client_binary = true;
                    }
                    _ => {}
                }
            }
            _ = tokio::time::sleep(Duration::from_millis(10)) => {}
        }
        if exchange
            && !sent_host_messages
            && listener
                .events()
                .contains(&Recorded::State(LinkState::Connected))
        {
            sent_host_messages = true;
            let _ = host_cmd_tx
                .send(PeerCommand::Text {
                    text: host_text.to_owned(),
                })
                .await;
            let _ = host_cmd_tx
                .send(PeerCommand::Binary {
                    channel: "files".to_owned(),
                    bytes: host_binary.clone(),
                })
                .await;
            client.send_text(Channel::Rpc, client_text.to_owned());
            client.send_binary(Channel::Files, client_binary.clone());
        }
    }

    let events = listener.events();
    let offer_sdp = offers
        .lock()
        .expect("offers")
        .last()
        .cloned()
        .unwrap_or_default();
    let client_candidates = candidates.lock().expect("candidates").clone();
    client.close();
    host_task.abort();
    let _ = host_task.await;
    RelayOutcome {
        events,
        offer_sdp,
        client_candidates,
        host_candidates,
        host_verified_auth,
        host_saw_client_text,
        host_saw_client_binary,
        host_saw_hello,
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn relay_client_and_host_exchange_over_turn() {
    let turn = TestTurnServer::start().await;
    let outcome = run_relay_session(&turn, false, true).await;
    assert!(
        outcome.host_saw_hello,
        "host did not receive protocol hello"
    );
    assert!(outcome.host_verified_auth, "DTLS-bound auth did not verify");
    assert!(
        outcome.host_saw_client_text,
        "host did not receive rpc text"
    );
    assert!(
        outcome.host_saw_client_binary,
        "host did not receive binary files message"
    );
    assert!(
        outcome.events.iter().any(
            |event| matches!(event, Recorded::Text(Channel::Rpc, text) if text == "host-rpc-text")
        ),
        "client did not receive rpc text: {:?}",
        outcome.events
    );
    assert!(
        outcome.events.iter().any(|event| matches!(event, Recorded::Binary(Channel::Files, bytes) if bytes == &vec![9_u8, 8, 7, 6, 5])),
        "client did not receive binary files message"
    );
    assert!(
        outcome
            .events
            .contains(&Recorded::State(LinkState::Connected)),
        "client never reported connected"
    );
    assert!(!outcome.client_candidates.is_empty());
    for candidate in &outcome.client_candidates {
        assert!(
            candidate.contains(" typ relay"),
            "client offered a non-relay candidate: {candidate}"
        );
        assert!(
            !candidate.contains(" typ host"),
            "client offered a host candidate: {candidate}"
        );
    }
    assert!(
        !outcome.offer_sdp.contains(" typ host"),
        "relay offer leaked a host candidate: {}",
        outcome.offer_sdp
    );
    assert!(
        !outcome.host_candidates.is_empty()
            && outcome
                .host_candidates
                .iter()
                .all(|candidate| candidate.contains(" typ relay")),
        "host candidates: {:?}",
        outcome.host_candidates
    );
    assert!(
        turn.allocations.load(Ordering::SeqCst) >= 2,
        "both peers must allocate a relay"
    );
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn relay_rejects_wrong_host_key() {
    let turn = TestTurnServer::start().await;
    let outcome = run_relay_session(&turn, true, false).await;
    assert!(!outcome.host_verified_auth);
    assert!(
        !outcome
            .events
            .contains(&Recorded::State(LinkState::Connected)),
        "wrong host key must never count as connected: {:?}",
        outcome.events
    );
    assert!(
        outcome
            .events
            .iter()
            .any(|event| matches!(event, Recorded::Close(4001, _))),
        "wrong host key must close with 4001: {:?}",
        outcome.events
    );
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn relay_allocation_failure_is_a_clean_connect_error() {
    let listener = Recorder::new();
    let client = Arc::new(LinkClient::new(LinkConfig {
        client_name: "relay-fail".to_owned(),
        relay: Some(RelayConfig {
            host_id: RELAY_HOST_ID.to_owned(),
            device_id: RELAY_DEVICE_ID.to_owned(),
            credentials: TurnCredentials {
                urls: vec!["https://not-a-turn.example".to_owned()],
                username: "secret-user".to_owned(),
                credential: "secret-pass".to_owned(),
                ttl: 3600,
            },
        }),
        connect_timeout: None,
    }));
    client.set_listener(Arc::new(listener.clone()));
    let (offer_tx, mut offer_rx) = tokio::sync::mpsc::unbounded_channel();
    let (candidate_tx, mut candidate_rx) = tokio::sync::mpsc::unbounded_channel();
    let offers = Arc::new(Mutex::new(Vec::new()));
    let candidates = Arc::new(Mutex::new(Vec::new()));
    let signaling = Arc::new(RelaySignal {
        offer_tx,
        candidate_tx,
        offers,
        candidates,
    });
    let signer = Arc::new(RelayTestSigner {
        host_pubkey: VerifyingKey::from(&SigningKey::from_bytes(&[31_u8; 32])),
        device_key: SigningKey::from_bytes(&[47_u8; 32]),
    });
    let error = client
        .connect(signaling, signer)
        .expect_err("allocation must fail cleanly");
    let message = error.to_string();
    assert!(
        matches!(error, sevn_link::client::LinkError::ConnectFailed(_)),
        "unexpected error: {error:?}"
    );
    assert!(!message.contains("secret-user"), "{message}");
    assert!(!message.contains("secret-pass"), "{message}");
    assert!(
        offer_rx.try_recv().is_err(),
        "no offer on allocation failure"
    );
    assert!(
        candidate_rx.try_recv().is_err(),
        "no candidates on allocation failure"
    );
    assert!(
        !listener
            .events()
            .contains(&Recorded::State(LinkState::Connected))
    );
    client.close();
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum SecurityMode {
    WrongKey,
    NoChallenge,
    Good,
}

struct SecurityOutcome {
    events: Vec<Recorded>,
    host_verified_auth: bool,
    host_saw_queued_text: bool,
    queued_text_before_welcome: bool,
    host_saw_queued_binary: bool,
}

const EARLY_QUEUED_TEXT: &str = "queued-before-welcome";
const EARLY_QUEUED_BINARY: [u8; 5] = [1, 2, 3, 4, 5];
const MALICIOUS_BINARY: [u8; 4] = [0xde, 0xad, 0xbe, 0xef];

async fn run_relay_security_session(turn: &TestTurnServer, mode: SecurityMode) -> SecurityOutcome {
    let host_seed = [31_u8; 32];
    let wrong_seed = [99_u8; 32];
    let device_seed = [47_u8; 32];
    let host_key = SigningKey::from_bytes(&host_seed);
    let host_pubkey = VerifyingKey::from(&host_key);
    let device_key = SigningKey::from_bytes(&device_seed);
    let device_pubkey = VerifyingKey::from(&device_key).to_bytes();

    let client_credentials = turn.credentials("client-user", "client-pass");
    let host_credentials = turn.credentials("host-user", "host-pass");
    let listener = Recorder::new();
    let client = Arc::new(LinkClient::new(LinkConfig {
        client_name: "relay-security-test".to_owned(),
        relay: Some(RelayConfig {
            host_id: RELAY_HOST_ID.to_owned(),
            device_id: RELAY_DEVICE_ID.to_owned(),
            credentials: client_credentials,
        }),
        connect_timeout: None,
    }));
    client.set_listener(Arc::new(listener.clone()));
    let (offer_tx, mut offer_rx) = tokio::sync::mpsc::unbounded_channel();
    let (candidate_tx, mut candidate_rx) = tokio::sync::mpsc::unbounded_channel();
    let offers = Arc::new(Mutex::new(Vec::new()));
    let candidates = Arc::new(Mutex::new(Vec::new()));
    let signaling = Arc::new(RelaySignal {
        offer_tx,
        candidate_tx,
        offers: Arc::clone(&offers),
        candidates: Arc::clone(&candidates),
    });
    let signer = Arc::new(RelayTestSigner {
        host_pubkey,
        device_key,
    });
    client
        .connect(signaling, signer)
        .expect("client connect starts");
    let offer_sdp = tokio::time::timeout(Duration::from_secs(5), offer_rx.recv())
        .await
        .expect("offer timeout")
        .expect("offer");

    let (host_cmd_tx, host_cmd_rx) = tokio::sync::mpsc::channel(64);
    let (host_event_tx, mut host_event_rx) = tokio::sync::mpsc::channel(256);
    let host_task = sevn_link::peer::spawn(
        "relay-security-peer".to_owned(),
        json!({"kind": "offer", "sdp": offer_sdp}),
        host_cmd_rx,
        host_event_tx,
        Some(CaptureSource::Disabled),
        Some(host_credentials),
    );

    // App commands queued as soon as the offer is out, before the host is verified.
    client.send_text(Channel::Rpc, EARLY_QUEUED_TEXT.to_owned());
    client.send_binary(Channel::Files, EARLY_QUEUED_BINARY.to_vec());
    let _early_stream = client.open_stream("early".to_owned());

    let malicious_evt = json!({
        "t": "evt",
        "s": 99,
        "k": "turn.delta",
        "d": {"agent_id": "agent_evil", "text": "injected"},
    })
    .to_string();
    let malicious_welcome = json!({
        "t": "welcome",
        "proto": 1,
        "host_seq": 0,
        "caps": [],
    })
    .to_string();
    let mut host_fps: Option<(String, String)> = None;
    let challenge_nonce = [7_u8; 32];
    let mut malicious_sent = false;
    let mut challenge_sent = false;
    let mut auth_verified = false;
    let mut auth_seen_at: Option<Instant> = None;
    let mut welcome_sent = false;
    let mut welcome_sent_at: Option<Instant> = None;
    let mut saw_queued_text = false;
    let mut queued_before_welcome = false;
    let mut saw_queued_binary = false;
    let started = Instant::now();
    let deadline = started + Duration::from_secs(8);
    while Instant::now() < deadline {
        let events = listener.events();
        let closed_unauthorized = events
            .iter()
            .any(|event| matches!(event, Recorded::Close(4001, _)))
            || (events.contains(&Recorded::State(LinkState::Closed))
                && !events.contains(&Recorded::State(LinkState::Connected)));
        match mode {
            SecurityMode::WrongKey if closed_unauthorized => break,
            SecurityMode::NoChallenge
                if malicious_sent && started.elapsed() >= Duration::from_millis(700) =>
            {
                break;
            }
            SecurityMode::Good
                if events.contains(&Recorded::State(LinkState::Connected))
                    && saw_queued_text
                    && saw_queued_binary
                    && welcome_sent_at
                        .is_some_and(|at| at.elapsed() >= Duration::from_millis(250)) =>
            {
                break;
            }
            _ => {}
        }
        if mode == SecurityMode::Good
            && auth_verified
            && !welcome_sent
            && auth_seen_at.is_some_and(|at| at.elapsed() >= Duration::from_millis(250))
        {
            welcome_sent = true;
            welcome_sent_at = Some(Instant::now());
            let _ = host_cmd_tx
                .send(PeerCommand::Text {
                    text: malicious_welcome.clone(),
                })
                .await;
            continue;
        }
        tokio::select! {
            Some(candidate) = candidate_rx.recv() => {
                let _ = host_cmd_tx
                    .send(PeerCommand::Signal(json!({
                        "kind": "candidate",
                        "candidate": candidate,
                        "sdp_mid": "0",
                        "sdp_mline_index": 0,
                    })))
                    .await;
            }
            Some(envelope) = host_event_rx.recv() => {
                match envelope.event {
                    PeerEvent::Signal(value) if value["kind"] == "answer" => {
                        let sdp = value["sdp"].as_str().expect("answer sdp").to_owned();
                        let candidates = value["candidates"]
                            .as_array()
                            .cloned()
                            .unwrap_or_default();
                        let lines: Vec<String> = candidates
                            .into_iter()
                            .filter_map(|item| item.as_str().map(str::to_owned))
                            .collect();
                        client.on_answer(sdp, lines);
                    }
                    PeerEvent::Signal(value) if value["kind"] == "candidate" => {
                        if let Some(line) = value["candidate"].as_str() {
                            client.on_candidate(line.to_owned());
                        }
                    }
                    PeerEvent::Open { client_fp, host_fp } => {
                        if let (Some(client_fp), Some(host_fp)) = (client_fp, host_fp) {
                            host_fps = Some((client_fp, host_fp));
                        }
                        if !malicious_sent {
                            malicious_sent = true;
                            let _ = host_cmd_tx
                                .send(PeerCommand::TextOn {
                                    channel: "events".to_owned(),
                                    text: malicious_evt.clone(),
                                })
                                .await;
                            let _ = host_cmd_tx
                                .send(PeerCommand::TextOn {
                                    channel: "events".to_owned(),
                                    text: malicious_welcome.clone(),
                                })
                                .await;
                            let _ = host_cmd_tx
                                .send(PeerCommand::Binary {
                                    channel: "files".to_owned(),
                                    bytes: MALICIOUS_BINARY.to_vec(),
                                })
                                .await;
                        }
                    }
                    PeerEvent::Text { text } => {
                        if text == EARLY_QUEUED_TEXT {
                            saw_queued_text = true;
                            if !welcome_sent {
                                queued_before_welcome = true;
                            }
                            continue;
                        }
                        let Ok(frame) = serde_json::from_str::<Value>(&text) else {
                            continue;
                        };
                        match frame.get("t").and_then(Value::as_str) {
                            Some("hello") if mode != SecurityMode::NoChallenge => {
                                let (client_fp, host_fp) = host_fps
                                    .clone()
                                    .expect("DTLS fingerprints before challenge");
                                let sign_seed = if matches!(mode, SecurityMode::WrongKey) {
                                    &wrong_seed
                                } else {
                                    &host_seed
                                };
                                let signature = sign_challenge(
                                    sign_seed,
                                    &challenge_nonce,
                                    &client_fp,
                                    &host_fp,
                                )
                                .expect("sign challenge");
                                let challenge = json!({
                                    "t": "challenge",
                                    "nonce": b64u_encode(&challenge_nonce),
                                    "host": RELAY_HOST_ID,
                                    "host_sig": signature,
                                });
                                let _ = host_cmd_tx
                                    .send(PeerCommand::Text { text: challenge.to_string() })
                                    .await;
                                challenge_sent = true;
                            }
                            Some("auth") if matches!(mode, SecurityMode::Good) => {
                                assert!(challenge_sent);
                                let (client_fp, host_fp) = host_fps
                                    .clone()
                                    .expect("DTLS fingerprints for auth");
                                let signature = frame
                                    .get("device_sig")
                                    .and_then(Value::as_str)
                                    .expect("device_sig");
                                verify_device_auth(
                                    &device_pubkey,
                                    &challenge_nonce,
                                    &host_fp,
                                    &client_fp,
                                    signature,
                                )
                                .expect("client auth verifies");
                                auth_verified = true;
                                auth_seen_at = Some(Instant::now());
                            }
                            _ => {}
                        }
                    }
                    PeerEvent::Binary { channel: None, bytes } if bytes == EARLY_QUEUED_BINARY => {
                        saw_queued_binary = true;
                    }
                    _ => {}
                }
            }
            _ = tokio::time::sleep(Duration::from_millis(10)) => {}
        }
    }

    let events = listener.events();
    client.close();
    host_task.abort();
    let _ = host_task.await;
    SecurityOutcome {
        events,
        host_verified_auth: auth_verified,
        host_saw_queued_text: saw_queued_text,
        queued_text_before_welcome: queued_before_welcome,
        host_saw_queued_binary: saw_queued_binary,
    }
}

fn assert_no_pre_verification_leaks(outcome: &SecurityOutcome) {
    assert!(
        !outcome
            .events
            .iter()
            .any(|event| matches!(event, Recorded::Text(Channel::Events, _))),
        "events text crossed before host verification: {:?}",
        outcome.events
    );
    assert!(
        !outcome.events.iter().any(|event| matches!(
            event,
            Recorded::Text(_, text)
                if text.contains("\"t\":\"welcome\"") || text.contains("\"t\":\"evt\"")
        )),
        "fake handshake/event frame reached the app: {:?}",
        outcome.events
    );
    assert!(
        !outcome.events.iter().any(|event| matches!(
            event,
            Recorded::Binary(Channel::Files, bytes) if bytes == &MALICIOUS_BINARY
        )),
        "binary files data crossed before host verification: {:?}",
        outcome.events
    );
    let connected = outcome
        .events
        .iter()
        .position(|event| matches!(event, Recorded::State(LinkState::Connected)));
    if let Some(opened) = outcome.events.iter().position(
        |event| matches!(event, Recorded::Open(Channel::Stream(handle)) if handle.id == "early"),
    ) {
        assert!(
            connected.is_some_and(|position| opened > position),
            "peer-created stream opened before the host was verified: {:?}",
            outcome.events
        );
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn relay_wrong_key_host_cannot_inject_before_verification() {
    let turn = TestTurnServer::start().await;
    let outcome = run_relay_security_session(&turn, SecurityMode::WrongKey).await;
    assert!(!outcome.host_verified_auth);
    assert!(
        !outcome
            .events
            .contains(&Recorded::State(LinkState::Connected)),
        "wrong host key must never report connected: {:?}",
        outcome.events
    );
    assert!(
        outcome
            .events
            .iter()
            .any(|event| matches!(event, Recorded::Close(4001, _))),
        "wrong host key must close with 4001: {:?}",
        outcome.events
    );
    assert_no_pre_verification_leaks(&outcome);
    assert!(
        !outcome.host_saw_queued_text && !outcome.host_saw_queued_binary,
        "queued app data reached the unverified host: text={} binary={}",
        outcome.host_saw_queued_text,
        outcome.host_saw_queued_binary
    );
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn relay_host_without_challenge_cannot_inject_or_receive_queued_app_data() {
    let turn = TestTurnServer::start().await;
    let outcome = run_relay_security_session(&turn, SecurityMode::NoChallenge).await;
    assert!(!outcome.host_verified_auth);
    assert!(
        !outcome
            .events
            .contains(&Recorded::State(LinkState::Connected)),
        "a host that never challenged must never report connected: {:?}",
        outcome.events
    );
    assert_no_pre_verification_leaks(&outcome);
    assert!(
        !outcome.host_saw_queued_text && !outcome.host_saw_queued_binary,
        "queued app data reached the host without verification: text={} binary={}",
        outcome.host_saw_queued_text,
        outcome.host_saw_queued_binary
    );
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn relay_good_host_receives_queued_app_data_only_after_welcome() {
    let turn = TestTurnServer::start().await;
    let outcome = run_relay_security_session(&turn, SecurityMode::Good).await;
    assert!(outcome.host_verified_auth);
    assert!(
        outcome
            .events
            .contains(&Recorded::State(LinkState::Connected)),
        "good host must connect: {:?}",
        outcome.events
    );
    assert_no_pre_verification_leaks(&outcome);
    assert!(
        outcome.host_saw_queued_text,
        "queued app text must arrive after welcome: {:?}",
        outcome.events
    );
    assert!(
        outcome.host_saw_queued_binary,
        "queued app binary must arrive after welcome: {:?}",
        outcome.events
    );
    assert!(
        !outcome.queued_text_before_welcome,
        "app text was written before the host sent welcome"
    );
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn close_cancels_a_silent_turn_allocation_promptly() {
    let sock = tokio::net::UdpSocket::bind("127.0.0.1:0")
        .await
        .expect("bind silent TURN");
    let addr = sock.local_addr().expect("silent TURN addr");
    let received = Arc::new(AtomicUsize::new(0));
    let counter = Arc::clone(&received);
    let server = tokio::spawn(async move {
        let mut buf = [0_u8; 2048];
        loop {
            if sock.recv_from(&mut buf).await.is_ok() {
                counter.fetch_add(1, Ordering::SeqCst);
            }
        }
    });
    let listener = Recorder::new();
    let client = Arc::new(LinkClient::new(LinkConfig {
        client_name: "silent-turn".to_owned(),
        relay: Some(RelayConfig {
            host_id: RELAY_HOST_ID.to_owned(),
            device_id: RELAY_DEVICE_ID.to_owned(),
            credentials: TurnCredentials {
                urls: vec![format!("turn:127.0.0.1:{}?transport=udp", addr.port())],
                username: "silent-user".to_owned(),
                credential: "silent-pass".to_owned(),
                ttl: 3600,
            },
        }),
        connect_timeout: None,
    }));
    client.set_listener(Arc::new(listener.clone()));
    let (offer_tx, mut offer_rx) = tokio::sync::mpsc::unbounded_channel();
    let (candidate_tx, _candidate_rx) = tokio::sync::mpsc::unbounded_channel();
    let offers = Arc::new(Mutex::new(Vec::new()));
    let candidates = Arc::new(Mutex::new(Vec::new()));
    let signaling = Arc::new(RelaySignal {
        offer_tx,
        candidate_tx,
        offers,
        candidates,
    });
    let signer = Arc::new(RelayTestSigner {
        host_pubkey: VerifyingKey::from(&SigningKey::from_bytes(&[31_u8; 32])),
        device_key: SigningKey::from_bytes(&[47_u8; 32]),
    });
    let connect_client = Arc::clone(&client);
    let connecting = std::thread::spawn(move || connect_client.connect(signaling, signer));
    let wait_deadline = Instant::now() + Duration::from_secs(2);
    while received.load(Ordering::SeqCst) == 0 && Instant::now() < wait_deadline {
        tokio::time::sleep(Duration::from_millis(5)).await;
    }
    assert!(
        received.load(Ordering::SeqCst) > 0,
        "client never started TURN allocation"
    );
    let started = Instant::now();
    client.close();
    let result = tokio::task::spawn_blocking(move || connecting.join().expect("connect thread"))
        .await
        .expect("join task");
    let elapsed = started.elapsed();
    assert!(
        result.is_err(),
        "connect must fail when close cancels allocation, got {result:?}"
    );
    assert!(
        elapsed < Duration::from_millis(700),
        "close took {elapsed:?} to cancel a silent TURN allocation"
    );
    assert!(
        offer_rx.try_recv().is_err(),
        "a cancelled allocation must not send an offer"
    );
    assert!(
        !listener
            .events()
            .contains(&Recorded::State(LinkState::Connected)),
        "a cancelled allocation must never report connected"
    );
    tokio::time::sleep(Duration::from_millis(150)).await;
    assert!(
        offer_rx.try_recv().is_err(),
        "no offer may appear after close returned"
    );
    server.abort();
}

#[test]
fn allocation_timeout_caps_long_and_keeps_short_values() {
    assert_eq!(
        sevn_link::turn::allocation_timeout(Duration::from_secs(60)),
        Duration::from_secs(8)
    );
    assert_eq!(
        sevn_link::turn::allocation_timeout(Duration::from_millis(250)),
        Duration::from_millis(250)
    );
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn allocation_timeout_is_capped_at_eight_seconds() {
    let sock = tokio::net::UdpSocket::bind("127.0.0.1:0")
        .await
        .expect("bind silent TURN");
    let addr = sock.local_addr().expect("silent TURN addr");
    let server = tokio::spawn(async move {
        let mut buf = [0_u8; 2048];
        loop {
            if sock.recv_from(&mut buf).await.is_err() {
                return;
            }
        }
    });
    let credentials = TurnCredentials {
        urls: vec![format!("turn:127.0.0.1:{}?transport=udp", addr.port())],
        username: "cap-user".to_owned(),
        credential: "cap-pass".to_owned(),
        ttl: 3600,
    };
    let started = Instant::now();
    let outcome = tokio::time::timeout(
        Duration::from_secs(11),
        sevn_link::turn::allocate_with_timeout(&credentials, None, Duration::from_secs(60)),
    )
    .await;
    let elapsed = started.elapsed();
    assert!(
        outcome.is_ok(),
        "allocation with a 60s request must still stop near 8s"
    );
    assert!(outcome.expect("timed out").is_err());
    assert!(
        elapsed >= Duration::from_secs(7),
        "allocation stopped too early: {elapsed:?}"
    );
    assert!(
        elapsed < Duration::from_secs(10),
        "allocation exceeded the cap: {elapsed:?}"
    );
    server.abort();
}

#[test]
fn turn_credentials_debug_redacts_secrets() {
    let credentials = TurnCredentials {
        urls: vec!["turn:relay.example:3478?transport=udp".to_owned()],
        username: "hidden-username".to_owned(),
        credential: "hidden-credential".to_owned(),
        ttl: 3600,
    };
    let debug = format!("{credentials:?}");
    assert!(!debug.contains("hidden-username"), "{debug}");
    assert!(!debug.contains("hidden-credential"), "{debug}");
    let config = LinkConfig {
        client_name: "debug-test".to_owned(),
        relay: Some(RelayConfig {
            host_id: RELAY_HOST_ID.to_owned(),
            device_id: RELAY_DEVICE_ID.to_owned(),
            credentials,
        }),
        connect_timeout: None,
    };
    let debug = format!("{config:?}");
    assert!(!debug.contains("hidden-username"), "{debug}");
    assert!(!debug.contains("hidden-credential"), "{debug}");
}
