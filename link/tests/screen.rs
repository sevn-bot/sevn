//! Screen capture and D9 measurement contracts (plan 0075 W1.1).

use std::path::PathBuf;
use std::process::Command;

use serde_json::Value;

fn repo_root() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("../../..")
        .canonicalize()
        .expect("repo root")
}

/// Capture one frame of a new virtual desktop. `-noreset` matters: Xvfb otherwise resets when
/// its last client leaves, and a capture that connects again at that moment is refused.
#[cfg(target_os = "linux")]
fn capture_virtual_desktop(screen: &str) -> std::process::Output {
    with_virtual_desktop(screen, |display| {
        Command::new(env!("CARGO_BIN_EXE_sevn-link"))
            .args(["selftest", "capture-once", "--screen-source", "desktop"])
            .env("DISPLAY", display)
            .output()
    })
}

/// Run a program on a new virtual desktop.
#[cfg(target_os = "linux")]
fn with_virtual_desktop(
    screen: &str,
    run: impl FnOnce(&str) -> std::io::Result<std::process::Output>,
) -> std::process::Output {
    use std::io::{BufRead, BufReader};
    use std::process::Stdio;

    let mut xvfb = Command::new("Xvfb")
        .args(["-displayfd", "1", "-noreset", "-screen", "0", screen])
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .expect("start Xvfb");
    let mut number = String::new();
    let ready = BufReader::new(xvfb.stdout.take().expect("Xvfb stdout")).read_line(&mut number);
    let output = run(&format!(":{}", number.trim()));
    let _ = xvfb.kill();
    let _ = xvfb.wait();
    ready.expect("display number");
    output.expect("run on the virtual desktop")
}

#[cfg(target_os = "linux")]
#[test]
fn x11_capture_frame_size() {
    let output = capture_virtual_desktop("1280x1024x24");
    assert!(
        output.status.success(),
        "x11 capture selftest failed: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    let report: Value = serde_json::from_slice(&output.stdout).expect("capture json");
    let width = report.get("width").and_then(Value::as_u64).unwrap_or(0);
    let height = report.get("height").and_then(Value::as_u64).unwrap_or(0);
    assert!(width > 0 && height > 0, "empty x11 frame: {report}");
    assert!(width <= 1920, "frame wider than 1920px: {width}");
    assert!(height <= 1200, "unexpected frame height: {height}");
}

#[cfg(not(target_os = "linux"))]
#[test]
#[ignore = "linux only"]
fn x11_capture_frame_size() {
    // X11 capture runs in the Linux CI job with Xvfb.
}

#[test]
#[ignore = "live"]
fn macos_capture_live() {
    if !cfg!(target_os = "macos") {
        return;
    }
    let output = Command::new(env!("CARGO_BIN_EXE_sevn-link"))
        .args(["selftest", "capture-once", "--screen-source", "host"])
        .output()
        .expect("run live capture selftest");
    assert!(
        output.status.success(),
        "macOS capture failed: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    let report: Value = serde_json::from_slice(&output.stdout).expect("capture json");
    assert!(
        report.get("width").and_then(Value::as_u64).unwrap_or(0) > 0
            && report.get("height").and_then(Value::as_u64).unwrap_or(0) > 0
    );
}

#[test]
fn measure_script_outputs_all_d9_fields() {
    let script = repo_root().join("link/scripts/measure_screen.sh");
    assert!(
        script.is_file(),
        "measure script missing: {}",
        script.display()
    );
    let output = Command::new("bash")
        .arg(&script)
        .arg("--dry-run")
        .current_dir(repo_root())
        .output()
        .expect("run measure_screen.sh");
    assert!(
        output.status.success(),
        "measure_screen.sh --dry-run failed: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    let report: Value = serde_json::from_slice(&output.stdout).expect("measure json");
    for key in [
        "p95_glass_ms",
        "p95_turn_ms",
        "open_to_first_frame_ms",
        "fps",
        "bitrate_mbps",
        "cpu_percent",
        "frame_loss_percent",
    ] {
        assert!(
            report.get(key).map(Value::is_number).unwrap_or(false),
            "missing numeric D9 field {key}: {report}"
        );
    }
    assert_eq!(
        report.get("source").and_then(Value::as_str),
        Some("test-pattern")
    );
    assert!(report.get("passed").map(Value::is_boolean).unwrap_or(false));
}

#[derive(Default)]
struct FakeStream {
    started: usize,
    stopped: usize,
    latest: Option<sevn_link::screen::Frame>,
    changed: bool,
    asleep: bool,
    start_error: Option<sevn_link::screen::ScreenError>,
    stop_reason: Option<String>,
    by_user: bool,
}

impl sevn_link::screen::live::CaptureStream for FakeStream {
    fn start(&mut self) -> Result<(), sevn_link::screen::ScreenError> {
        self.started += 1;
        self.changed = false;
        if let Some(err) = self.start_error.take() {
            return Err(err);
        }
        Ok(())
    }

    fn stop(&mut self) {
        self.stopped += 1;
        self.latest = None;
        self.stop_reason = None;
    }

    fn take_latest(&mut self) -> Option<sevn_link::screen::Frame> {
        self.latest.take()
    }

    fn display_changed(&mut self) -> bool {
        std::mem::take(&mut self.changed)
    }

    fn is_asleep(&self) -> bool {
        self.asleep
    }

    fn stop_reason(&self) -> Option<String> {
        self.stop_reason.clone()
    }

    fn stopped_by_user(&self) -> bool {
        self.stop_reason.is_some() && self.by_user
    }
}

fn test_frame(marker: u8) -> sevn_link::screen::Frame {
    sevn_link::screen::Frame::new(2, 2, 1, vec![marker; 2 * 2 * 3])
}

#[test]
fn live_capture_is_viewer_gated_newest_wins_and_stops_cleanly() {
    use sevn_link::screen::live::LiveCapture;

    let mut live = LiveCapture::new(FakeStream::default());
    assert!(live.capture(10).is_err(), "no capture without a viewer");
    assert_eq!(live.stream().started, 0);
    assert_eq!(live.stream().stopped, 0);

    live.viewer_attached().expect("viewer starts stream");
    assert!(live.is_running());
    assert_eq!(live.stream().started, 1);
    live.stream_mut().latest = Some(test_frame(1));
    live.stream_mut().latest = Some(test_frame(2));
    live.stream_mut().latest = Some(test_frame(3));
    let newest = live.capture(20).expect("newest frame");
    assert_eq!(
        newest.rgb,
        vec![3; 12],
        "only the newest queued frame is kept"
    );

    live.viewer_detached();
    assert!(!live.is_running());
    assert_eq!(live.stream().stopped, 1);
    assert!(live.capture(30).is_err());
    assert_eq!(live.stream().started, 1, "no restart after detach");

    live.viewer_attached().expect("reattach starts stream");
    live.stream_mut().latest = Some(test_frame(4));
    live.stream_mut().changed = true;
    live.display_changed().expect("display change restarts");
    assert_eq!(live.stream().started, 3);
    assert_eq!(live.stream().stopped, 2);
    assert!(live.is_running());

    live.stream_mut().latest = Some(test_frame(5));
    live.sleep();
    assert!(!live.is_running());
    assert!(live.capture(40).is_err(), "sleep captures nothing");
    live.wake().expect("wake restarts while viewer attached");
    assert!(live.is_running());
    live.stream_mut().latest = Some(test_frame(6));
    assert_eq!(live.capture(50).expect("wake frame").rgb, vec![6; 12]);

    live.sleep();
    live.stream_mut().asleep = true;
    live.wake().expect("wake engine state");
    assert!(live.capture(60).is_err(), "asleep display captures nothing");
    assert!(!live.is_running());

    live.stop();
    assert!(!live.is_viewer_attached());
    assert!(!live.is_running());
}

#[test]
fn live_capture_resumes_after_observed_sleep_and_display_change_without_helpers() {
    use sevn_link::screen::live::LiveCapture;

    let mut live = LiveCapture::new(FakeStream::default());
    live.viewer_attached().expect("viewer starts stream");
    assert_eq!(live.stream().started, 1);
    live.stream_mut().latest = Some(test_frame(1));
    assert_eq!(live.capture(10).expect("initial frame").rgb, vec![1; 12]);

    // The display sleeps: capture observes it, stops the stream, and reports an error.
    live.stream_mut().asleep = true;
    assert!(live.capture(20).is_err());
    assert!(!live.is_running());
    assert_eq!(live.stream().stopped, 1);

    // The display wakes: the very next capture restarts without a wake() call.
    live.stream_mut().asleep = false;
    live.stream_mut().latest = Some(test_frame(2));
    assert_eq!(live.capture(30).expect("resumed frame").rgb, vec![2; 12]);
    assert!(live.is_running());
    assert_eq!(live.stream().started, 2, "capture restarted after sleep");

    // A display reconfiguration observed during capture also restarts the stream.
    live.stream_mut().changed = true;
    assert!(live.capture(40).is_err(), "new stream has no frame yet");
    assert!(live.is_running());
    assert_eq!(live.stream().started, 3);
    assert_eq!(live.stream().stopped, 2);
    live.stream_mut().latest = Some(test_frame(3));
    assert_eq!(
        live.capture(50).expect("frame after display change").rgb,
        vec![3; 12]
    );
}

#[test]
fn live_capture_counts_viewers_and_stops_only_when_the_last_detaches() {
    use sevn_link::screen::live::LiveCapture;

    let mut live = LiveCapture::new(FakeStream::default());
    live.viewer_attached().expect("first viewer");
    live.viewer_attached().expect("second viewer");
    assert_eq!(live.viewer_count(), 2);
    assert!(live.is_running());
    assert_eq!(
        live.stream().started,
        1,
        "one shared stream for both viewers"
    );

    live.viewer_detached();
    assert_eq!(live.viewer_count(), 1);
    assert!(
        live.is_running(),
        "first detach must keep capture for the second viewer"
    );
    assert_eq!(live.stream().stopped, 0);
    live.stream_mut().latest = Some(test_frame(7));
    assert_eq!(
        live.capture(10).expect("remaining viewer frame").rgb,
        vec![7; 12]
    );

    live.viewer_detached();
    assert_eq!(live.viewer_count(), 0);
    assert!(!live.is_running());
    assert_eq!(live.stream().stopped, 1);
    live.viewer_detached();
    assert_eq!(live.viewer_count(), 0, "extra detach is ignored");
}

#[test]
fn wait_for_first_frame_polls_until_frame_and_bounds_the_wait() {
    use std::time::{Duration, Instant};

    use sevn_link::screen::ScreenError;
    use sevn_link::screen::live::wait_for_first_frame;

    let mut calls = 0;
    let frame = wait_for_first_frame(
        |timestamp_us| {
            calls += 1;
            if calls < 3 {
                Err(ScreenError::NoFrameYet)
            } else {
                Ok(sevn_link::screen::Frame::new(
                    2,
                    2,
                    timestamp_us,
                    vec![9; 12],
                ))
            }
        },
        Duration::from_secs(1),
    )
    .expect("third poll yields the first frame");
    assert_eq!(calls, 3);
    assert_eq!(frame.rgb, vec![9; 12]);

    let started = Instant::now();
    let timed_out = wait_for_first_frame(
        |_| Err::<sevn_link::screen::Frame, _>(ScreenError::NoFrameYet),
        Duration::from_millis(30),
    )
    .expect_err("a missing first frame times out");
    assert!(timed_out.to_string().contains("timed out"), "{timed_out}");
    assert!(
        started.elapsed() < Duration::from_secs(1),
        "wait must be bounded"
    );

    let mut attempts = 0;
    let denied = wait_for_first_frame(
        |_| {
            attempts += 1;
            Err::<sevn_link::screen::Frame, _>(ScreenError::NeedsPermission("no".to_owned()))
        },
        Duration::from_secs(1),
    )
    .expect_err("permission errors fail immediately");
    assert_eq!(attempts, 1);
    assert!(denied.to_string().contains("no"));
}

#[test]
fn snapshot_wait_for_first_frame_does_not_disturb_a_live_viewer() {
    use std::time::Duration;

    use sevn_link::screen::live::{LiveCapture, wait_for_first_frame};
    use sevn_link::screen::{Frame, ScreenError};

    let mut live = LiveCapture::new(FakeStream::default());
    live.viewer_attached()
        .expect("live viewer starts the stream");
    assert_eq!(live.viewer_count(), 1);
    assert_eq!(live.stream().started, 1);

    // A snapshot opens a second viewer while the live viewer stays attached.
    live.viewer_attached()
        .expect("snapshot viewer shares capture");
    assert_eq!(live.viewer_count(), 2);
    assert_eq!(
        live.stream().started,
        1,
        "one capture shared by both viewers"
    );
    let mut polls = 0;
    let frame = wait_for_first_frame(
        |timestamp_us| {
            polls += 1;
            if polls == 2 {
                live.stream_mut().latest = Some(Frame::new(2, 2, timestamp_us, vec![8; 12]));
            }
            live.capture(timestamp_us)
        },
        Duration::from_secs(1),
    )
    .expect("snapshot gets the first frame");
    assert_eq!(polls, 2);
    assert_eq!(frame.rgb, vec![8; 12]);

    // The snapshot detaches; the live viewer keeps its running stream and frames.
    live.viewer_detached();
    assert_eq!(live.viewer_count(), 1);
    assert!(live.is_running());
    assert_eq!(live.stream().stopped, 0);
    assert_eq!(
        live.capture(99).expect("live viewer stays fed").rgb,
        vec![8; 12]
    );
    assert_eq!(live.stream().started, 1);

    live.viewer_detached();
    assert_eq!(live.viewer_count(), 0);
    assert!(!live.is_running());
    assert_eq!(live.stream().stopped, 1);
    assert!(matches!(
        live.capture(100),
        Err(ScreenError::Capture(message)) if message.contains("paused")
    ));
}

#[test]
fn capture_jpeg_selftest_returns_a_decodable_jpeg() {
    let output = Command::new(env!("CARGO_BIN_EXE_sevn-link"))
        .args([
            "selftest",
            "capture-jpeg",
            "--screen-source",
            "test-pattern",
        ])
        .output()
        .expect("run capture-jpeg selftest");
    assert!(
        output.status.success(),
        "capture-jpeg selftest failed: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    let report: Value = serde_json::from_slice(&output.stdout).expect("capture jpeg json");
    assert_eq!(
        report.get("mime").and_then(Value::as_str),
        Some("image/jpeg")
    );
    let encoded = report
        .get("data")
        .and_then(Value::as_str)
        .expect("base64 jpeg data");
    let bytes = base64::Engine::decode(&base64::engine::general_purpose::STANDARD, encoded)
        .expect("valid base64");
    assert!(bytes.starts_with(b"\xff\xd8"), "not a JPEG");
    assert!(report.get("width").and_then(Value::as_u64).unwrap_or(0) > 0);
    assert!(report.get("height").and_then(Value::as_u64).unwrap_or(0) > 0);
}

#[cfg(target_os = "linux")]
#[test]
fn x11_capture_crops_odd_desktop_to_even_frame() {
    let output = capture_virtual_desktop("1365x768x24");
    assert!(
        output.status.success(),
        "odd x11 capture selftest failed: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    let report: Value = serde_json::from_slice(&output.stdout).expect("capture json");
    assert_eq!(report.get("width").and_then(Value::as_u64), Some(1364));
    assert_eq!(report.get("height").and_then(Value::as_u64), Some(768));
}

#[cfg(not(target_os = "linux"))]
#[test]
#[ignore = "linux only"]
fn x11_capture_crops_odd_desktop_to_even_frame() {}

#[test]
fn x11_dimensions_crop_to_positive_even_frame() {
    assert_eq!(
        sevn_link::screen::x11::even_dimensions(1365, 768),
        (1364, 768)
    );
    assert_eq!(
        sevn_link::screen::x11::even_dimensions(1280, 1023),
        (1280, 1022)
    );
}

#[test]
fn x11_target_dimensions_bound_capture_while_preserving_aspect() {
    use sevn_link::screen::x11::{MAX_CAPTURE_HEIGHT, MAX_CAPTURE_WIDTH, target_dimensions};

    assert_eq!(target_dimensions(800, 600), (800, 600));
    assert_eq!(target_dimensions(1365, 768), (1364, 768));
    assert_eq!(target_dimensions(3840, 2160), (1920, 1080));
    assert_eq!(
        target_dimensions(2560, 1600),
        (MAX_CAPTURE_WIDTH, MAX_CAPTURE_HEIGHT)
    );
    assert_eq!(target_dimensions(1080, 1920), (674, 1200));
    assert_eq!(target_dimensions(1, 1), (0, 0));
}

#[test]
fn x11_decode_rows_reads_masked_pixels_by_byte_order_and_stride() {
    use sevn_link::screen::x11::{PixelLayout, decode_rows};

    let layout = PixelLayout {
        bits_per_pixel: 32,
        byte_order: 0,
        red_mask: 0x00ff_0000,
        green_mask: 0x0000_ff00,
        blue_mask: 0x0000_00ff,
    };
    let little_endian = [
        0x00, 0x00, 0xff, 0x00, 0x00, 0xff, 0x00, 0x00, 0xaa, 0xaa, 0xaa, 0xaa, //
        0xff, 0x00, 0x00, 0x00, 0x1e, 0x14, 0x0a, 0x00, 0xbb, 0xbb, 0xbb, 0xbb,
    ];
    assert_eq!(
        decode_rows(&little_endian, 12, 2, 2, 2, 2, layout).expect("little endian rows"),
        vec![255, 0, 0, 0, 255, 0, 0, 0, 255, 10, 20, 30]
    );
    let big_endian = [
        0x00, 0xff, 0x00, 0x00, 0x00, 0x00, 0xff, 0x00, 0xaa, 0xaa, 0xaa, 0xaa, //
        0x00, 0x00, 0x00, 0xff, 0x00, 0x0a, 0x14, 0x1e, 0xbb, 0xbb, 0xbb, 0xbb,
    ];
    assert_eq!(
        decode_rows(
            &big_endian,
            12,
            2,
            2,
            2,
            2,
            PixelLayout {
                byte_order: 1,
                ..layout
            }
        )
        .expect("big endian rows"),
        vec![255, 0, 0, 0, 255, 0, 0, 0, 255, 10, 20, 30]
    );

    let packed_24 = PixelLayout {
        bits_per_pixel: 24,
        byte_order: 0,
        red_mask: 0x00ff_0000,
        green_mask: 0x0000_ff00,
        blue_mask: 0x0000_00ff,
    };
    let rows_24 = [0x00, 0x00, 0xff, 0xff, 0x00, 0x00, 0xcc, 0xcc];
    assert_eq!(
        decode_rows(&rows_24, 8, 2, 1, 2, 1, packed_24).expect("24-bit rows"),
        vec![255, 0, 0, 0, 0, 255]
    );

    let rgb565 = PixelLayout {
        bits_per_pixel: 16,
        byte_order: 0,
        red_mask: 0xf800,
        green_mask: 0x07e0,
        blue_mask: 0x001f,
    };
    let rows_16 = [0x00, 0xf8, 0xe0, 0x07, 0x1f, 0x00, 0xdd, 0xdd];
    assert_eq!(
        decode_rows(&rows_16, 8, 3, 1, 3, 1, rgb565).expect("16-bit rows"),
        vec![255, 0, 0, 0, 255, 0, 0, 0, 255]
    );
}

#[test]
fn x11_decode_rows_downscales_from_contiguous_rows() {
    use sevn_link::screen::x11::{PixelLayout, decode_rows};

    let layout = PixelLayout {
        bits_per_pixel: 32,
        byte_order: 0,
        red_mask: 0x00ff_0000,
        green_mask: 0x0000_ff00,
        blue_mask: 0x0000_00ff,
    };
    let mut data = Vec::new();
    for y in 0..2 {
        for x in 0..4 {
            let pixel: u32 = if y == 0 {
                0
            } else {
                match x {
                    0 => 0x00ff_0000,
                    1 => 0x0000_ff00,
                    2 => 0x0000_00ff,
                    _ => 0x00ff_ffff,
                }
            };
            data.extend_from_slice(&pixel.to_le_bytes());
        }
    }
    let rgb = decode_rows(&data, 16, 4, 2, 2, 1, layout).expect("downscaled frame");
    assert_eq!(rgb, vec![0, 255, 0, 255, 255, 255]);
}

#[test]
fn live_capture_rolls_back_partial_attach_and_rejects_asleep_display() {
    use sevn_link::screen::ScreenError;
    use sevn_link::screen::live::LiveCapture;

    let mut live = LiveCapture::new(FakeStream::default());
    live.stream_mut().start_error = Some(ScreenError::NeedsPermission(
        "Screen Recording permission is needed".to_owned(),
    ));
    let err = live
        .viewer_attached()
        .expect_err("capture start failure must fail attach");
    assert!(matches!(err, ScreenError::NeedsPermission(_)), "{err:?}");
    assert_eq!(live.viewer_count(), 0, "partial viewer attach rolled back");
    assert!(!live.is_running());
    assert!(live.capture(1).is_err());

    live.viewer_attached()
        .expect("retry attaches after failure clears");
    assert_eq!(live.viewer_count(), 1);
    assert!(live.is_running());
    live.viewer_detached();

    live.stream_mut().asleep = true;
    let asleep = live
        .viewer_attached()
        .expect_err("a sleeping display fails attach");
    assert_eq!(asleep.to_string(), "the display is asleep");
    assert_eq!(live.viewer_count(), 0);
    assert!(!live.is_running());
}

#[test]
fn live_capture_never_restarts_or_repeats_a_frame_after_the_system_stops_it() {
    use sevn_link::screen::ScreenError;
    use sevn_link::screen::live::LiveCapture;

    let mut live = LiveCapture::new(FakeStream::default());
    live.viewer_attached().expect("viewer starts stream");
    live.stream_mut().latest = Some(test_frame(1));
    assert!(live.capture(10).is_ok());

    // Someone pressed "Stop Sharing": sharing again must be a new decision.
    live.stream_mut().stop_reason = Some("the user stopped sharing".to_owned());
    for at in [20, 30] {
        assert_eq!(
            live.capture(at),
            Err(ScreenError::Stopped("the user stopped sharing".to_owned()))
        );
    }
    assert!(!live.is_running());
    assert_eq!(live.stream().started, 1, "capture must not restart itself");

    live.viewer_detached();
    live.viewer_attached().expect("a new viewer starts again");
    assert_eq!(live.stream().started, 2);
    live.stream_mut().latest = Some(test_frame(2));
    assert_eq!(live.capture(40).expect("new frame").rgb, vec![2; 12]);

    // A second viewer that attaches before the stop was noticed also gets a live stream.
    live.stream_mut().stop_reason = Some("the stream failed".to_owned());
    live.viewer_attached().expect("second viewer");
    assert_eq!(live.stream().started, 3);
    live.stream_mut().latest = Some(test_frame(3));
    assert_eq!(live.capture(50).expect("restarted frame").rgb, vec![3; 12]);
}

#[test]
fn a_stop_is_not_forgotten_when_the_display_sleeps_or_changes_first() {
    use sevn_link::screen::ScreenError;
    use sevn_link::screen::live::LiveCapture;

    type Live = LiveCapture<FakeStream>;
    type Interrupt = fn(&mut Live);
    let interruptions: [(&str, Interrupt); 4] = [
        ("sleep seen by capture", |live| {
            live.stream_mut().asleep = true;
            let _ = live.capture(20);
            live.stream_mut().asleep = false;
        }),
        ("display change seen by capture", |live| {
            live.stream_mut().changed = true;
        }),
        ("sleep and wake", |live| {
            live.sleep();
            live.wake().expect("wake");
        }),
        ("display change", |live| {
            live.display_changed().expect("display change");
        }),
    ];
    for (name, interrupt) in interruptions {
        let mut live = LiveCapture::new(FakeStream::default());
        live.viewer_attached().expect("viewer starts stream");
        live.stream_mut().stop_reason = Some("the user stopped sharing".to_owned());
        live.stream_mut().by_user = true;
        interrupt(&mut live);
        assert_eq!(
            live.capture(30),
            Err(ScreenError::Stopped("the user stopped sharing".to_owned())),
            "{name}"
        );
        assert_eq!(live.stream().started, 1, "{name}: sharing started again");
    }
}

#[test]
fn a_stream_the_system_ends_for_sleep_resumes_on_wake() {
    use sevn_link::screen::ScreenError;
    use sevn_link::screen::live::LiveCapture;

    let mut live = LiveCapture::new(FakeStream::default());
    live.viewer_attached().expect("viewer starts stream");
    live.stream_mut().asleep = true;
    live.stream_mut().stop_reason = Some("the display went away".to_owned());
    assert_eq!(live.capture(10), Err(ScreenError::Asleep));
    live.stream_mut().asleep = false;
    assert_eq!(live.capture(20), Err(ScreenError::NoFrameYet));
    assert_eq!(live.stream().started, 2);
}

/// Every viewer captures from its own thread. Runs itself again with `DISPLAY` set, because
/// a test must not change the environment of the tests that run beside it.
#[cfg(target_os = "linux")]
#[test]
fn x11_viewers_capture_at_the_same_time() {
    use sevn_link::screen::x11;

    const CHILD: &str = "SEVN_TEST_X11_VIEWERS";
    if std::env::var_os(CHILD).is_none() {
        let output = with_virtual_desktop("640x480x24", |display| {
            Command::new(std::env::current_exe()?)
                .args(["--exact", "x11_viewers_capture_at_the_same_time"])
                .env("DISPLAY", display)
                .env(CHILD, "1")
                .output()
        });
        assert!(
            output.status.success(),
            "{}\n{}",
            String::from_utf8_lossy(&output.stdout),
            String::from_utf8_lossy(&output.stderr)
        );
        return;
    }
    std::thread::scope(|scope| {
        for viewer in 0..4 {
            scope.spawn(move || {
                for index in 0..30 {
                    let frame = x11::capture_display(index).expect("capture");
                    assert_eq!((frame.width, frame.height), (640, 480));
                    if index % 10 == viewer {
                        // A viewer that leaves must not take the desktop from the others.
                        x11::release_display();
                    }
                }
            });
        }
    });
}
