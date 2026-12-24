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
}

impl sevn_link::screen::live::CaptureStream for FakeStream {
    fn start(&mut self) -> Result<(), sevn_link::screen::ScreenError> {
        self.started += 1;
        self.changed = false;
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
