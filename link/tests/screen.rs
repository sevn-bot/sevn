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

#[cfg(target_os = "linux")]
#[test]
fn x11_capture_frame_size() {
    let mut command = Command::new(env!("CARGO_BIN_EXE_sevn-link"));
    command.args(["selftest", "capture-once", "--screen-source", "desktop"]);
    let output = if std::env::var_os("DISPLAY").is_some() {
        command.output().expect("run capture selftest")
    } else {
        Command::new("xvfb-run")
            .arg("-a")
            .arg(env!("CARGO_BIN_EXE_sevn-link"))
            .args(["selftest", "capture-once", "--screen-source", "desktop"])
            .output()
            .expect("run capture selftest under xvfb")
    };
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
    let output = Command::new("xvfb-run")
        .args([
            "-a",
            "-s",
            "-screen 0 1365x768x24",
            env!("CARGO_BIN_EXE_sevn-link"),
            "selftest",
            "capture-once",
            "--screen-source",
            "desktop",
        ])
        .output()
        .expect("run odd-sized x11 capture under xvfb");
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
