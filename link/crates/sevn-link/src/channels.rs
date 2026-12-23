//! Data channel names and protocol-frame routing (plan 0065 D6).

use serde_json::Value;

pub const CHANNEL_RPC: u16 = 0;
pub const CHANNEL_EVENTS: u16 = 1;
pub const CHANNEL_FILES: u16 = 2;

pub const CHANNEL_SPECS: [(u16, &str); 3] = [
    (CHANNEL_RPC, "rpc"),
    (CHANNEL_EVENTS, "events"),
    (CHANNEL_FILES, "files"),
];

pub const CHANNEL_LABELS: [&str; 3] = ["rpc", "events", "files"];

/// D6: `rpc` carries requests/responses, `events` carries `evt`/`tick` frames.
pub fn channel_for_text(text: &str) -> &'static str {
    match serde_json::from_str::<Value>(text) {
        Ok(Value::Object(object)) => match object.get("t").and_then(Value::as_str) {
            Some("evt" | "tick") => "events",
            _ => "rpc",
        },
        _ => "rpc",
    }
}

pub fn is_known_label(label: &str) -> bool {
    CHANNEL_LABELS.contains(&label) || label.starts_with("stream:")
}

pub fn stream_label(stream_id: &str) -> String {
    format!("stream:{stream_id}")
}
