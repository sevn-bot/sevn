//! sevn-link-proto wire codec tests (plan 0065 W1.1, D2).

use std::fs;
use std::path::Path;

use serde_json::json;
use sevn_link_proto::{
    Frame, HELLO_VERSION, MAX_FRAME_BYTES, ProtoError, decode_frame, encode_frame,
    normalize_protocol_frame, validate_hello,
};

#[test]
fn frame_roundtrip_each_kind() {
    let frames = vec![
        Frame::ConnOpen {
            conn_id: "c1".into(),
            transport: "webrtc".into(),
            device: Some("dev_1".into()),
            client_fp: None,
            host_fp: None,
        },
        Frame::ConnOpen {
            conn_id: "c2".into(),
            transport: "webrtc".into(),
            device: None,
            client_fp: None,
            host_fp: None,
        },
        Frame::ConnText {
            conn_id: "c1".into(),
            text: "{\"t\":\"hello\"}".into(),
        },
        Frame::ConnBinary {
            conn_id: "c1".into(),
            bytes: vec![0, 1, 2, 250, 255],
            channel: None,
        },
        Frame::ConnBinary {
            conn_id: "c1".into(),
            bytes: vec![9, 8, 7],
            channel: Some("stream:abc".into()),
        },
        Frame::ConnClose {
            conn_id: "c1".into(),
            code: 1000,
            reason: "closed".into(),
        },
        Frame::Signal {
            conn_id: "c1".into(),
            json: json!({"kind": "offer", "sdp": "v=0"}),
        },
        Frame::Metrics {
            json: json!({"connections": []}),
        },
        Frame::EdgeRequest {
            id: "ctl_1".into(),
            kind: "peer.hello".into(),
            payload: json!({"peer": "peer_1"}),
        },
        Frame::EdgeResponse {
            id: "ctl_1".into(),
            kind: "peer.hello".into(),
            payload: json!({"accept": false}),
        },
        Frame::Hello {
            version: HELLO_VERSION,
        },
    ];
    for frame in frames {
        let bytes = encode_frame(&frame).expect("encode");
        let len = u32::from_be_bytes([bytes[0], bytes[1], bytes[2], bytes[3]]) as usize;
        assert_eq!(bytes.len(), 4 + len);
        assert!(len >= 2);
        let decoded = decode_frame(&bytes).expect("decode");
        assert_eq!(decoded, frame);
    }
}

#[test]
fn rejects_frame_over_2mib() {
    let huge = Frame::ConnText {
        conn_id: "c1".into(),
        text: "x".repeat(MAX_FRAME_BYTES),
    };
    assert!(matches!(
        encode_frame(&huge),
        Err(ProtoError::TooLarge { .. })
    ));

    let mut wire = Vec::new();
    wire.extend_from_slice(&((MAX_FRAME_BYTES as u32) + 1).to_be_bytes());
    wire.push(0x02);
    wire.extend_from_slice(b"{}");
    assert!(matches!(
        decode_frame(&wire),
        Err(ProtoError::TooLarge { .. })
    ));

    assert!(matches!(decode_frame(&[0, 0]), Err(ProtoError::Truncated)));
    assert!(matches!(
        decode_frame(&[0, 0, 0, 2, 0x55, b'}']),
        Err(ProtoError::InvalidKind(0x55))
    ));
}

#[test]
fn hello_version_mismatch_errors() {
    let ok = Frame::Hello {
        version: HELLO_VERSION,
    };
    assert_eq!(validate_hello(&ok).expect("ok"), HELLO_VERSION);
    let mismatch = Frame::Hello {
        version: HELLO_VERSION + 1,
    };
    assert_eq!(
        validate_hello(&mismatch),
        Err(ProtoError::VersionMismatch {
            got: HELLO_VERSION + 1,
            expected: HELLO_VERSION,
        })
    );
    let encoded = encode_frame(&mismatch).expect("encode");
    let decoded = decode_frame(&encoded).expect("decode");
    assert!(matches!(
        validate_hello(&decoded),
        Err(ProtoError::VersionMismatch { .. })
    ));
}

#[test]
fn frames_vectors_rust() {
    let path = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../../contracts/vectors/frames.json");
    let text = fs::read_to_string(&path).expect("read frames.json");
    let value: serde_json::Value = serde_json::from_str(&text).expect("parse vectors");
    let object = value.as_object().expect("vectors object");
    assert!(!object.is_empty());
    for (name, entry) in object {
        let canonical = serde_json::to_string(entry).expect("serialize vector");
        let roundtrip =
            normalize_protocol_frame(&canonical).unwrap_or_else(|err| panic!("{name}: {err}"));
        assert_eq!(
            roundtrip, canonical,
            "vector {name} must round-trip byte-identically"
        );
        let carried = Frame::ConnText {
            conn_id: "vector".into(),
            text: canonical.clone(),
        };
        let bytes = encode_frame(&carried).expect("encode vector frame");
        match decode_frame(&bytes).expect("decode vector frame") {
            Frame::ConnText { text, .. } => assert_eq!(text, canonical, "vector {name}"),
            other => panic!("unexpected frame {other:?}"),
        }
    }
}
