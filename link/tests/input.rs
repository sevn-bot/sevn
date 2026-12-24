//! Normalized input mapping and paste bounds (plan 0075 W1.2; green after W3).

use std::process::Command;

use serde_json::Value;

fn selftest(args: &[&str]) -> Value {
    let output = Command::new(env!("CARGO_BIN_EXE_sevn-link"))
        .arg("selftest")
        .args(args)
        .output()
        .expect("run selftest");
    assert!(
        output.status.success(),
        "selftest {args:?} failed: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    serde_json::from_slice(&output.stdout).expect("selftest json")
}

#[test]
#[ignore = "green after W3"]
fn normalized_coords_map_to_pixels() {
    let report = selftest(&["input-map", "0.5", "0.25", "1280", "800"]);
    assert_eq!(report.get("x").and_then(Value::as_u64), Some(640));
    assert_eq!(report.get("y").and_then(Value::as_u64), Some(200));
    let edge = selftest(&["input-map", "1.0", "1.0", "1280", "800"]);
    assert_eq!(edge.get("x").and_then(Value::as_u64), Some(1279));
    assert_eq!(edge.get("y").and_then(Value::as_u64), Some(799));
}

#[test]
#[ignore = "green after W3"]
fn paste_limit_64k() {
    let ok = selftest(&["input-paste", "65536"]);
    assert_eq!(ok.get("accepted"), Some(&Value::Bool(true)));
    let too_big = selftest(&["input-paste", "65537"]);
    assert_eq!(too_big.get("accepted"), Some(&Value::Bool(false)));
    assert_eq!(
        too_big.get("error").and_then(Value::as_str),
        Some("paste_too_large")
    );
}
