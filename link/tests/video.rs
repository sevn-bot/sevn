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

async fn start_link(extra_args: &[&str], envs: &[(&str, &str)]) -> (ChildGuard, UnixStream) {
    let path = temp_sock();
    let listener = UnixListener::bind(&path).expect("bind unix listener");
    let mut command = Command::new(env!("CARGO_BIN_EXE_sevn-link"));
    command
        .args(["--sock", path.to_str().expect("path"), "--log-json"])
        .args(extra_args)
        .envs(envs.iter().copied())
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

/// A viewer peer that negotiated video and attached to the sidecar's screen source.
struct Viewer {
    _guard: ChildGuard,
    #[cfg_attr(not(target_os = "linux"), allow(dead_code))]
    stream: UnixStream,
    sock: UdpSocket,
    local_addr: std::net::SocketAddr,
    rtc: Rtc,
    frames: Vec<Vec<u8>>,
}

impl Viewer {
    /// Exchange packets once and keep any video frame that arrived.
    async fn pump(&mut self) {
        let mut buf = [0_u8; 16 * 1024];
        match self.rtc.poll_output().expect("poll output") {
            Output::Timeout(_) => {}
            Output::Transmit(transmit) => {
                let _ = self
                    .sock
                    .send_to(&transmit.contents, transmit.destination)
                    .await;
            }
            Output::Event(event) => {
                if let Event::MediaData(data) = event {
                    self.frames.push(data.data.to_vec());
                }
            }
        }
        while let Ok((size, source)) = self.sock.try_recv_from(&mut buf) {
            if let Ok(received) = Receive::new(Protocol::Udp, source, self.local_addr, &buf[..size])
            {
                let _ = self
                    .rtc
                    .handle_input(Input::Receive(Instant::now(), received));
            }
        }
        let _ = self.rtc.handle_input(Input::Timeout(Instant::now()));
        tokio::time::sleep(Duration::from_millis(5)).await;
    }

    async fn pump_until_frames(&mut self, count: usize) {
        let deadline = Instant::now() + Duration::from_secs(8);
        while Instant::now() < deadline && self.frames.len() < count {
            self.pump().await;
        }
        assert!(
            self.frames.len() >= count,
            "received {} frames in time",
            self.frames.len()
        );
    }
}

async fn connect_viewer(source: &str, envs: &[(&str, &str)]) -> Viewer {
    let (guard, mut stream) = start_link(&["--screen-source", source], envs).await;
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

    Viewer {
        _guard: guard,
        stream,
        sock,
        local_addr,
        rtc,
        frames: Vec::new(),
    }
}

#[tokio::test]
async fn test_pattern_track_negotiates_h264() {
    let mut viewer = connect_viewer("test-pattern", &[]).await;
    viewer.pump_until_frames(2).await;
    assert!(viewer.frames.iter().all(|frame| !frame.is_empty()));
}

#[cfg(target_os = "linux")]
#[tokio::test]
async fn a_desktop_that_goes_away_reports_the_view_as_lost() {
    use std::io::{BufRead, BufReader};

    let mut xvfb = Command::new("Xvfb")
        .args(["-displayfd", "1", "-noreset", "-screen", "0", "640x480x24"])
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .expect("start Xvfb");
    let mut number = String::new();
    BufReader::new(xvfb.stdout.take().expect("Xvfb stdout"))
        .read_line(&mut number)
        .expect("display number");
    let xvfb = ChildGuard(xvfb);
    let display = format!(":{}", number.trim());

    let mut viewer = connect_viewer("desktop", &[("DISPLAY", &display)]).await;
    viewer.pump_until_frames(2).await;
    // Freeze the X server first, so it dies while a capture waits for its answer: Xlib ends
    // the whole process then, unless told otherwise.
    let frozen = Command::new("kill")
        .args(["-STOP", &xvfb.0.id().to_string()])
        .status()
        .expect("freeze Xvfb");
    assert!(frozen.success());
    let blocked = Instant::now() + Duration::from_millis(300);
    while Instant::now() < blocked {
        viewer.pump().await;
    }
    drop(xvfb);

    let mut bytes = Vec::new();
    let deadline = Instant::now() + Duration::from_secs(12);
    let lost = 'wait: loop {
        assert!(Instant::now() < deadline, "the lost view was not reported");
        viewer.pump().await;
        let mut chunk = [0_u8; 4096];
        if let Ok(size) = viewer.stream.try_read(&mut chunk) {
            assert!(size > 0, "the sidecar went away with the desktop");
            bytes.extend_from_slice(&chunk[..size]);
        }
        while bytes.len() >= 4 {
            let size = u32::from_be_bytes([bytes[0], bytes[1], bytes[2], bytes[3]]) as usize;
            if bytes.len() < 4 + size {
                break;
            }
            let frame = decode_frame(&bytes[..4 + size]).expect("decode frame");
            bytes.drain(..4 + size);
            if let Frame::Signal { json, .. } = frame
                && json["kind"] == "screen"
            {
                break 'wait json;
            }
        }
    };
    assert_eq!(lost["lost"], true);
    assert_eq!(lost["error"]["code"], "not_available");
    assert_eq!(
        lost["error"]["message"], "could not open the X11 display",
        "{lost}"
    );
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

/// The test pattern counts its viewers process-wide, so tests that attach take turns.
static TEST_PATTERN: std::sync::Mutex<()> = std::sync::Mutex::new(());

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

    let _turn = TEST_PATTERN.lock().unwrap_or_else(|held| held.into_inner());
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

#[test]
fn attaching_a_desktop_that_cannot_be_captured_reports_the_reason() {
    use sevn_link::screen::{CaptureSource, x11};
    use sevn_link::video_track::VideoTrack;

    let mut track = VideoTrack::from_encoder(CaptureSource::Desktop, Box::new(NoopEncoder));
    let attached = track.attach_viewer(Instant::now());
    // CI may or may not have a display; attaching must agree with what capture can do.
    assert_eq!(attached, x11::capture_display(0).map(|_| ()));
    assert_eq!(track.is_attached(), attached.is_ok());
}

#[test]
fn video_timestamps_never_go_back_when_a_viewer_returns() {
    use sevn_link::screen::{CaptureSource, TestPattern};
    use sevn_link::video_track::VideoTrack;

    let _turn = TEST_PATTERN.lock().unwrap_or_else(|held| held.into_inner());
    let source = CaptureSource::TestPattern(TestPattern::new(64, 36));
    let mut track = VideoTrack::from_encoder(source, Box::new(NoopEncoder));
    let start = Instant::now();
    let mut stamp = |at: u64, reattach: bool| {
        let now = start + Duration::from_secs(at);
        if reattach {
            track.detach_viewer();
            track.attach_viewer(now).expect("attach");
        }
        let frame = track.advance(now).expect("frame due").expect("encoded");
        frame.timestamp_us
    };
    let first = stamp(0, true);
    let slow = stamp(10, false);
    let returned = stamp(20, true);
    assert!(first < slow, "{first} {slow}");
    assert!(slow < returned, "{slow} then {returned} after reattaching");
}

#[test]
fn a_view_is_lost_when_capture_stopped_but_not_while_the_display_sleeps() {
    use sevn_link::encode::EncodeError;
    use sevn_link::screen::{CaptureSource, ScreenError, TestPattern};
    use sevn_link::video_track::{CAPTURE_LOST_AFTER, VideoTrack};

    let _turn = TEST_PATTERN.lock().unwrap_or_else(|held| held.into_inner());
    let source = CaptureSource::TestPattern(TestPattern::new(64, 36));
    let mut track = VideoTrack::from_encoder(source, Box::new(NoopEncoder));
    let now = Instant::now();
    track.attach_viewer(now).expect("attach");
    let later = now + CAPTURE_LOST_AFTER * 2;
    let stopped = EncodeError::Capture(ScreenError::Stopped("stopped".to_owned()));
    assert!(track.is_lost(now, &stopped));
    let asleep = EncodeError::Capture(ScreenError::Asleep);
    assert!(!track.is_lost(later, &asleep));
    let encoder = EncodeError::Encoder("slow".to_owned());
    assert!(!track.is_lost(later, &encoder));
}

struct BrokenEncoder;

impl sevn_link::encode::VideoEncoder for BrokenEncoder {
    fn encode(
        &mut self,
        _frame: &sevn_link::screen::Frame,
    ) -> Result<sevn_link::encode::EncodedFrame, sevn_link::encode::EncodeError> {
        Err(sevn_link::encode::EncodeError::Encoder(
            "no session".to_owned(),
        ))
    }
}

#[test]
fn a_failing_encoder_is_replaced_by_the_fallback() {
    use sevn_link::encode::{FallbackEncoder, VideoEncoder, openh264::OpenH264Encoder};
    use sevn_link::screen::Frame;

    let frame = Frame::new(64, 36, 1, vec![40; 64 * 36 * 3]);
    let mut encoder = FallbackEncoder::new(Box::new(BrokenEncoder), || {
        Ok(Box::new(OpenH264Encoder::new()?))
    });
    let first = encoder.encode(&frame).expect("software encoder");
    assert!(first.keyframe && !first.data.is_empty());

    let mut broken = FallbackEncoder::new(Box::new(BrokenEncoder), || Ok(Box::new(BrokenEncoder)));
    for _ in 0..2 {
        let error = broken.encode(&frame).expect_err("nothing works");
        assert_eq!(error.to_string(), "encode: no session");
    }
}

#[test]
fn a_view_is_lost_when_no_frame_can_be_encoded() {
    use sevn_link::screen::{CaptureSource, TestPattern};
    use sevn_link::video_track::{CAPTURE_LOST_AFTER, VideoTrack};

    let _turn = TEST_PATTERN.lock().unwrap_or_else(|held| held.into_inner());
    let source = CaptureSource::TestPattern(TestPattern::new(64, 36));
    let mut track = VideoTrack::from_encoder(source, Box::new(BrokenEncoder));
    let start = Instant::now();
    track.attach_viewer(start).expect("attach");
    for (after, lost) in [
        (Duration::ZERO, false),
        (CAPTURE_LOST_AFTER / 2, false),
        (CAPTURE_LOST_AFTER, true),
    ] {
        let now = start + after;
        let error = track.advance(now).expect("frame due").expect_err("broken");
        assert_eq!(track.is_lost(now, &error), lost, "after {after:?}");
    }
}
