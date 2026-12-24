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
#[ignore = "green after W2"]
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
#[ignore = "green after W2"]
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
