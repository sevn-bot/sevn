//! Video track negotiation and encoder pause contracts (plan 0075 W1.1).

use std::path::PathBuf;
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use serde_json::{Value, json};
use sevn_link_proto::{Frame, HELLO_VERSION, decode_frame, encode_frame, validate_hello};
use str0m::Candidate;
use str0m::change::{SdpAnswer, SdpPendingOffer};
use str0m::channel::{ChannelConfig, ChannelId, Reliability};
use str0m::media::{Direction, MediaKind};
use str0m::net::{Protocol, Receive};
use str0m::{Event, Input, Output, Rtc};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::{UdpSocket, UnixListener, UnixStream};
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
        .map(|duration| duration.as_nanos())
        .unwrap_or(0);
    let seq = SOCK_SEQ.fetch_add(1, Ordering::Relaxed);
    std::env::temp_dir().join(format!(
        "sevn-link-video-{}-{nanos}-{seq}.sock",
        std::process::id()
    ))
}

async fn send_frame(stream: &mut UnixStream, frame: &Frame) {
    let bytes = encode_frame(frame).expect("encode frame");
    stream.write_all(&bytes).await.expect("write frame");
    stream.flush().await.expect("flush");
}

async fn read_raw(stream: &mut UnixStream) -> Frame {
    let mut prefix = [0_u8; 4];
    timeout(Duration::from_secs(5), stream.read_exact(&mut prefix))
        .await
        .expect("read prefix timed out")
        .expect("read prefix");
    let len = u32::from_be_bytes(prefix) as usize;
    let mut body = vec![0_u8; len];
    timeout(Duration::from_secs(5), stream.read_exact(&mut body))
        .await
        .expect("read body timed out")
        .expect("read body");
    let mut full = Vec::with_capacity(4 + len);
    full.extend_from_slice(&prefix);
    full.extend_from_slice(&body);
    decode_frame(&full).expect("decode frame")
}

async fn start_link(extra_args: &[&str]) -> (ChildGuard, UnixStream) {
    let path = temp_sock();
    let listener = UnixListener::bind(&path).expect("bind unix listener");
    let mut command = Command::new(env!("CARGO_BIN_EXE_sevn-link"));
    command
        .args(["--sock", path.to_str().expect("path"), "--log-json"])
        .args(extra_args)
        .stdout(Stdio::piped())
        .stderr(Stdio::inherit());
    let child = command.spawn().expect("spawn sevn-link");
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

fn channel_config(id: u16, label: &str) -> ChannelConfig {
    ChannelConfig {
        label: label.to_owned(),
        ordered: true,
        reliability: Reliability::Reliable,
        negotiated: Some(id),
        protocol: String::new(),
    }
}

#[tokio::test]
async fn test_pattern_track_negotiates_h264() {
    let (_guard, mut stream) = start_link(&["--screen-source", "test-pattern"]).await;
    let sock = UdpSocket::bind("127.0.0.1:0")
        .await
        .expect("bind offerer udp");
    let local_addr = sock.local_addr().expect("local addr");
    let mut builder = Rtc::builder()
        .set_sctp_max_buffered_amount(4 * 1024 * 1024)
        .clear_codecs();
    builder
        .codec_config()
        .add_h264(108.into(), Some(109.into()), true, 0x0042_e01f);
    let mut rtc = builder.build(Instant::now());
    let candidate = Candidate::host(local_addr, "udp").expect("candidate");
    let local_sdp = rtc
        .add_local_candidate(candidate)
        .map(|added| added.to_sdp_string())
        .expect("local candidate");

    let mut change = rtc.sdp_api();
    let mut channels: Vec<(u16, String, ChannelId)> = Vec::new();
    for (id, label) in [(RPC, "rpc"), (EVENTS, "events"), (FILES, "files")] {
        let channel_id = change.add_channel_with_config(channel_config(id, label));
        channels.push((id, label.to_owned(), channel_id));
    }
    change.add_media(
        MediaKind::Video,
        Direction::RecvOnly,
        Some("sevn".to_owned()),
        Some("screen".to_owned()),
        None,
    );
    let (offer, pending): (_, SdpPendingOffer) = change.apply().expect("apply offer");
    let offer_sdp = offer.to_sdp_string();
    send_frame(
        &mut stream,
        &Frame::Signal {
            conn_id: "conn-video".into(),
            json: json!({"kind": "offer", "sdp": offer_sdp}),
        },
    )
    .await;
    send_frame(
        &mut stream,
        &Frame::Signal {
            conn_id: "conn-video".into(),
            json: json!({"kind": "candidate", "candidate": local_sdp}),
        },
    )
    .await;

    let answer = loop {
        let frame = timeout(Duration::from_secs(5), read_raw(&mut stream))
            .await
            .expect("answer timed out");
        if let Frame::Signal { conn_id, json } = frame
            && conn_id == "conn-video"
            && json.get("kind").and_then(Value::as_str) == Some("answer")
        {
            break json;
        }
    };
    let answer_sdp = answer
        .get("sdp")
        .and_then(Value::as_str)
        .expect("answer sdp")
        .to_owned();
    assert!(
        answer_sdp.contains("m=video"),
        "answer did not negotiate video:\n{answer_sdp}"
    );
    assert!(
        answer_sdp.contains("H264") || answer_sdp.contains("42e01f"),
        "answer did not select H264:\n{answer_sdp}"
    );
    assert!(
        answer_sdp.contains("a=sendonly") || answer_sdp.contains("a=sendrecv"),
        "host answer is not sending video:\n{answer_sdp}"
    );

    let parsed = SdpAnswer::from_sdp_string(&answer_sdp).expect("parse answer");
    rtc.sdp_api()
        .accept_answer(pending, parsed)
        .expect("accept answer");
    send_frame(
        &mut stream,
        &Frame::Signal {
            conn_id: "conn-video".into(),
            json: json!({"kind": "screen", "attach": true, "request_id": "attach-1"}),
        },
    )
    .await;
    let attached = loop {
        let frame = timeout(Duration::from_secs(5), read_raw(&mut stream))
            .await
            .expect("attach response timed out");
        if let Frame::Signal { conn_id, json } = frame
            && conn_id == "conn-video"
            && json.get("kind").and_then(Value::as_str) == Some("screen")
            && json.get("request_id").and_then(Value::as_str) == Some("attach-1")
        {
            break json;
        }
    };
    assert_eq!(attached.get("ok").and_then(Value::as_bool), Some(true));
    if let Some(candidates) = answer.get("candidates").and_then(Value::as_array) {
        for item in candidates.iter().filter_map(Value::as_str) {
            let line = item.trim().trim_start_matches("a=");
            if let Ok(remote) = Candidate::from_sdp_string(line) {
                rtc.add_remote_candidate(remote);
            }
        }
    }

    let mut frames: Vec<Vec<u8>> = Vec::new();
    let deadline = Instant::now() + Duration::from_secs(8);
    let mut buf = [0_u8; 16 * 1024];
    while Instant::now() < deadline && frames.len() < 2 {
        match rtc.poll_output().expect("poll output") {
            Output::Timeout(_) => {}
            Output::Transmit(transmit) => {
                let _ = sock.send_to(&transmit.contents, transmit.destination).await;
            }
            Output::Event(event) => {
                if let Event::MediaData(data) = event {
                    frames.push(data.data.to_vec());
                }
            }
        }
        loop {
            match sock.try_recv_from(&mut buf) {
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
        let _ = rtc.handle_input(Input::Timeout(Instant::now()));
        tokio::time::sleep(Duration::from_millis(5)).await;
    }
    assert!(
        frames.len() >= 2,
        "received {} test pattern frames in time",
        frames.len()
    );
    assert!(frames.iter().all(|frame| !frame.is_empty()));
}

#[test]
fn encoder_pauses_without_viewer() {
    let output = Command::new(env!("CARGO_BIN_EXE_sevn-link"))
        .args([
            "selftest",
            "encoder-pause",
            "--screen-source",
            "test-pattern",
        ])
        .output()
        .expect("run selftest");
    assert!(
        output.status.success(),
        "encoder-pause selftest failed: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    let report: Value = serde_json::from_slice(&output.stdout).expect("selftest json");
    assert_eq!(
        report.get("paused_without_viewer"),
        Some(&Value::Bool(true))
    );
    assert!(
        report
            .get("frames_after_viewer")
            .and_then(Value::as_u64)
            .unwrap_or(0)
            > 0
    );
}

struct NoopEncoder;

impl sevn_link::encode::VideoEncoder for NoopEncoder {
    fn encode(
        &mut self,
        frame: &sevn_link::screen::Frame,
    ) -> Result<sevn_link::encode::EncodedFrame, sevn_link::encode::EncodeError> {
        Ok(sevn_link::encode::EncodedFrame {
            data: frame.rgb.clone(),
            keyframe: true,
            timestamp_us: frame.timestamp_us,
        })
    }
}

#[test]
fn closing_or_detaching_one_video_track_never_stops_another_viewers_capture() {
    use sevn_link::screen::{CaptureSource, TestPattern};
    use sevn_link::video_track::VideoTrack;

    let source = || CaptureSource::TestPattern(TestPattern::default());
    let probe = source();
    let mut first = VideoTrack::from_encoder(source(), Box::new(NoopEncoder));
    let mut second = VideoTrack::from_encoder(source(), Box::new(NoopEncoder));
    let unattached = VideoTrack::from_encoder(source(), Box::new(NoopEncoder));
    let now = Instant::now();

    first.attach_viewer(now).expect("attach starts");
    assert_eq!(probe.viewer_count(), 1);
    // A peer that never attached a viewer closing must not stop capture.
    drop(unattached);
    assert_eq!(probe.viewer_count(), 1);
    assert!(first.is_attached());

    second.attach_viewer(now).expect("second attach starts");
    assert_eq!(probe.viewer_count(), 2);
    first
        .attach_viewer(now)
        .expect("attaching twice is idempotent");
    assert_eq!(probe.viewer_count(), 2, "attaching twice is idempotent");

    first.detach_viewer();
    assert_eq!(probe.viewer_count(), 1);
    assert!(second.is_attached());
    assert!(
        second.advance(now).is_some(),
        "the remaining viewer keeps encoding"
    );

    first.detach_viewer();
    assert_eq!(probe.viewer_count(), 1, "detaching twice is idempotent");
    drop(second);
    assert_eq!(
        probe.viewer_count(),
        0,
        "last attached track dropping stops capture"
    );
    drop(first);
    assert_eq!(probe.viewer_count(), 0);
}

#[test]
fn videotoolbox_fill_honors_padded_row_stride() {
    use sevn_link::encode::videotoolbox::fill_bgra_rows;
    use sevn_link::screen::Frame;

    let rgb = vec![
        1, 2, 3, 4, 5, 6, // row 0: two pixels
        7, 8, 9, 10, 11, 12, // row 1
    ];
    let frame = Frame::new(2, 2, 0, rgb);
    // Two pixels are 8 bytes per row; IOSurface pads each row to 12 bytes.
    let mut surface = vec![0xaa_u8; 24];
    fill_bgra_rows(&frame, 12, &mut surface).expect("padded fill succeeds");
    assert_eq!(
        &surface[0..8],
        &[3, 2, 1, 0xff, 6, 5, 4, 0xff],
        "first row copied from its start"
    );
    assert_eq!(&surface[8..12], &[0xaa; 4], "row 0 padding untouched");
    assert_eq!(
        &surface[12..20],
        &[9, 8, 7, 0xff, 12, 11, 10, 0xff],
        "second row must start at the padded stride, not tightly packed offset"
    );
    assert_eq!(&surface[20..24], &[0xaa; 4], "row 1 padding untouched");
    assert!(fill_bgra_rows(&frame, 7, &mut surface).is_err());
}

#[test]
fn video_track_attach_failure_does_not_mark_the_track_attached() {
    use sevn_link::screen::CaptureSource;
    use sevn_link::video_track::VideoTrack;

    let mut track = VideoTrack::from_encoder(CaptureSource::Disabled, Box::new(NoopEncoder));
    let now = Instant::now();
    let err = track
        .attach_viewer(now)
        .expect_err("disabled capture must fail attach");
    assert!(err.to_string().contains("disabled"), "{err}");
    assert!(!track.is_attached());
    assert!(track.advance(now).is_none());
    assert_eq!(track.frames_encoded(), 0);
}
