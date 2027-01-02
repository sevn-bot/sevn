//! Framing codec shared by sevn-link and the Unix-socket bridge (plan 0065 D2).

pub mod handshake;

use base64::Engine;
use base64::engine::general_purpose::STANDARD as BASE64;
use serde_json::{Value, json};
use thiserror::Error;

/// D2: maximum frame body (kind byte + JSON payload).
pub const MAX_FRAME_BYTES: usize = 2 * 1024 * 1024;
/// The protocol version in the link `hello` frame.
pub const HELLO_VERSION: u32 = 1;

pub const KIND_CONN_OPEN: u8 = 0x01;
pub const KIND_CONN_TEXT: u8 = 0x02;
pub const KIND_CONN_BINARY: u8 = 0x03;
pub const KIND_CONN_CLOSE: u8 = 0x04;
pub const KIND_SIGNAL: u8 = 0x10;
pub const KIND_METRICS: u8 = 0x20;
pub const KIND_EDGE_REQUEST: u8 = 0x30;
pub const KIND_EDGE_RESPONSE: u8 = 0x31;
pub const KIND_HELLO: u8 = 0x7F;

#[derive(Debug, Error, PartialEq, Eq)]
pub enum ProtoError {
    #[error("frame too large: {len} > {max}")]
    TooLarge { len: usize, max: usize },
    #[error("truncated frame")]
    Truncated,
    #[error("trailing bytes after frame")]
    TrailingBytes,
    #[error("unknown frame kind {0:#04x}")]
    InvalidKind(u8),
    #[error("invalid frame payload: {0}")]
    InvalidPayload(String),
    #[error("hello version mismatch: got {got}, expected {expected}")]
    VersionMismatch { got: u32, expected: u32 },
}

#[derive(Debug, Clone, PartialEq)]
pub enum Frame {
    ConnOpen {
        conn_id: String,
        transport: String,
        device: Option<String>,
        client_fp: Option<String>,
        host_fp: Option<String>,
    },
    ConnText {
        conn_id: String,
        text: String,
    },
    ConnBinary {
        conn_id: String,
        bytes: Vec<u8>,
        channel: Option<String>,
    },
    ConnClose {
        conn_id: String,
        code: u16,
        reason: String,
    },
    Signal {
        conn_id: String,
        json: Value,
    },
    Metrics {
        json: Value,
    },
    EdgeRequest {
        id: String,
        kind: String,
        payload: Value,
    },
    EdgeResponse {
        id: String,
        kind: String,
        payload: Value,
    },
    Hello {
        version: u32,
    },
}

/// Encode one complete frame: u32 BE length + kind byte + JSON payload.
pub fn encode_frame(frame: &Frame) -> Result<Vec<u8>, ProtoError> {
    let (kind, payload) = frame_body(frame)?;
    let body_len = 1 + payload.len();
    if body_len > MAX_FRAME_BYTES {
        return Err(ProtoError::TooLarge {
            len: body_len,
            max: MAX_FRAME_BYTES,
        });
    }
    let mut out = Vec::with_capacity(4 + body_len);
    out.extend_from_slice(&(body_len as u32).to_be_bytes());
    out.push(kind);
    out.extend_from_slice(&payload);
    Ok(out)
}

/// Decode one complete frame. The input must hold exactly one frame.
pub fn decode_frame(bytes: &[u8]) -> Result<Frame, ProtoError> {
    if bytes.len() < 4 {
        return Err(ProtoError::Truncated);
    }
    let len = u32::from_be_bytes([bytes[0], bytes[1], bytes[2], bytes[3]]) as usize;
    if len > MAX_FRAME_BYTES {
        return Err(ProtoError::TooLarge {
            len,
            max: MAX_FRAME_BYTES,
        });
    }
    if bytes.len() < 4 + len {
        return Err(ProtoError::Truncated);
    }
    if bytes.len() > 4 + len {
        return Err(ProtoError::TrailingBytes);
    }
    if len == 0 {
        return Err(ProtoError::Truncated);
    }
    let kind = bytes[4];
    let payload = &bytes[5..4 + len];
    decode_body(kind, payload)
}

/// Decode a frame body after the length prefix has been stripped.
pub fn decode_body(kind: u8, payload: &[u8]) -> Result<Frame, ProtoError> {
    if !matches!(
        kind,
        KIND_CONN_OPEN
            | KIND_CONN_TEXT
            | KIND_CONN_BINARY
            | KIND_CONN_CLOSE
            | KIND_SIGNAL
            | KIND_METRICS
            | KIND_EDGE_REQUEST
            | KIND_EDGE_RESPONSE
            | KIND_HELLO
    ) {
        return Err(ProtoError::InvalidKind(kind));
    }
    let value: Value = serde_json::from_slice(payload)
        .map_err(|err| ProtoError::InvalidPayload(err.to_string()))?;
    let object = value
        .as_object()
        .ok_or_else(|| ProtoError::InvalidPayload("payload is not an object".into()))?;
    let string = |key: &str| -> Result<String, ProtoError> {
        object
            .get(key)
            .and_then(Value::as_str)
            .map(str::to_owned)
            .ok_or_else(|| ProtoError::InvalidPayload(format!("missing {key}")))
    };
    match kind {
        KIND_CONN_OPEN => Ok(Frame::ConnOpen {
            conn_id: string("conn_id")?,
            transport: string("transport")?,
            device: object
                .get("device")
                .and_then(Value::as_str)
                .map(str::to_owned),
            client_fp: object
                .get("client_fp")
                .and_then(Value::as_str)
                .map(str::to_owned),
            host_fp: object
                .get("host_fp")
                .and_then(Value::as_str)
                .map(str::to_owned),
        }),
        KIND_CONN_TEXT => Ok(Frame::ConnText {
            conn_id: string("conn_id")?,
            text: string("text")?,
        }),
        KIND_CONN_BINARY => {
            let encoded = string("bytes")?;
            let bytes = BASE64
                .decode(encoded)
                .map_err(|err| ProtoError::InvalidPayload(err.to_string()))?;
            Ok(Frame::ConnBinary {
                conn_id: string("conn_id")?,
                bytes,
                channel: object
                    .get("channel")
                    .and_then(Value::as_str)
                    .map(str::to_owned),
            })
        }
        KIND_CONN_CLOSE => {
            let code = object
                .get("code")
                .and_then(Value::as_u64)
                .and_then(|value| u16::try_from(value).ok())
                .ok_or_else(|| ProtoError::InvalidPayload("missing code".into()))?;
            Ok(Frame::ConnClose {
                conn_id: string("conn_id")?,
                code,
                reason: object
                    .get("reason")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .to_owned(),
            })
        }
        KIND_SIGNAL => Ok(Frame::Signal {
            conn_id: string("conn_id")?,
            json: object
                .get("json")
                .cloned()
                .ok_or_else(|| ProtoError::InvalidPayload("missing json".into()))?,
        }),
        KIND_METRICS => Ok(Frame::Metrics {
            json: object
                .get("json")
                .cloned()
                .ok_or_else(|| ProtoError::InvalidPayload("missing json".into()))?,
        }),
        KIND_EDGE_REQUEST => Ok(Frame::EdgeRequest {
            id: string("id")?,
            kind: string("kind")?,
            payload: object
                .get("payload")
                .cloned()
                .ok_or_else(|| ProtoError::InvalidPayload("missing payload".into()))?,
        }),
        KIND_EDGE_RESPONSE => Ok(Frame::EdgeResponse {
            id: string("id")?,
            kind: string("kind")?,
            payload: object
                .get("payload")
                .cloned()
                .ok_or_else(|| ProtoError::InvalidPayload("missing payload".into()))?,
        }),
        KIND_HELLO => {
            let version = object
                .get("version")
                .and_then(Value::as_u64)
                .and_then(|value| u32::try_from(value).ok())
                .ok_or_else(|| ProtoError::InvalidPayload("missing version".into()))?;
            Ok(Frame::Hello { version })
        }
        other => Err(ProtoError::InvalidKind(other)),
    }
}

/// Produce the kind byte and JSON payload for one frame.
pub fn frame_body(frame: &Frame) -> Result<(u8, Vec<u8>), ProtoError> {
    let (kind, value) = match frame {
        Frame::ConnOpen {
            conn_id,
            transport,
            device,
            client_fp,
            host_fp,
        } => {
            let mut object = json!({"conn_id": conn_id, "transport": transport});
            if let Some(device) = device {
                object["device"] = Value::String(device.clone());
            }
            if let Some(client_fp) = client_fp {
                object["client_fp"] = Value::String(client_fp.clone());
            }
            if let Some(host_fp) = host_fp {
                object["host_fp"] = Value::String(host_fp.clone());
            }
            (KIND_CONN_OPEN, object)
        }
        Frame::ConnText { conn_id, text } => {
            (KIND_CONN_TEXT, json!({"conn_id": conn_id, "text": text}))
        }
        Frame::ConnBinary {
            conn_id,
            bytes,
            channel,
        } => {
            let mut object = json!({"conn_id": conn_id, "bytes": BASE64.encode(bytes)});
            if let Some(channel) = channel {
                object["channel"] = Value::String(channel.clone());
            }
            (KIND_CONN_BINARY, object)
        }
        Frame::ConnClose {
            conn_id,
            code,
            reason,
        } => (
            KIND_CONN_CLOSE,
            json!({"conn_id": conn_id, "code": code, "reason": reason}),
        ),
        Frame::Signal { conn_id, json } => (KIND_SIGNAL, json!({"conn_id": conn_id, "json": json})),
        Frame::Metrics { json } => (KIND_METRICS, json!({"json": json})),
        Frame::EdgeRequest { id, kind, payload } => (
            KIND_EDGE_REQUEST,
            json!({"id": id, "kind": kind, "payload": payload}),
        ),
        Frame::EdgeResponse { id, kind, payload } => (
            KIND_EDGE_RESPONSE,
            json!({"id": id, "kind": kind, "payload": payload}),
        ),
        Frame::Hello { version } => (KIND_HELLO, json!({"version": version})),
    };
    let payload =
        serde_json::to_vec(&value).map_err(|err| ProtoError::InvalidPayload(err.to_string()))?;
    Ok((kind, payload))
}

/// Check that a frame is the matching hello.
pub fn validate_hello(frame: &Frame) -> Result<u32, ProtoError> {
    match frame {
        Frame::Hello { version } if *version == HELLO_VERSION => Ok(*version),
        Frame::Hello { version } => Err(ProtoError::VersionMismatch {
            got: *version,
            expected: HELLO_VERSION,
        }),
        other => Err(ProtoError::InvalidPayload(format!(
            "expected hello, got {other:?}"
        ))),
    }
}

/// Canonical JSON text for a protocol frame (0001 D21 frame vectors).
pub fn normalize_protocol_frame(text: &str) -> Result<String, ProtoError> {
    let value: Value =
        serde_json::from_str(text).map_err(|err| ProtoError::InvalidPayload(err.to_string()))?;
    serde_json::to_string(&value).map_err(|err| ProtoError::InvalidPayload(err.to_string()))
}
