//! Client-mode edge helpers (plan 0080 D4, D7, D12): signed peer hello, TURN credentials,
//! and the DTLS-bound handshake through 0068's [`HandshakeSigner`] callbacks.

use serde_json::{Value, json};

use rand_core::{OsRng, RngCore};
use sevn_link_proto::handshake::{
    HandshakeError, b64u_encode, peer_hello_message, presence_message,
};

use crate::client::HandshakeSigner;
use crate::handshake::answer_challenge;
use crate::turn::TurnCredentials;

/// The edge peer socket URL for `edge_url` and `host_id` (`http(s)`/`ws(s)` base).
pub fn peer_socket_url(edge_url: &str, host_id: &str) -> Result<String, String> {
    let trimmed = edge_url.trim().trim_end_matches('/');
    let base = if let Some(rest) = trimmed.strip_prefix("https://") {
        format!("wss://{rest}")
    } else if let Some(rest) = trimmed.strip_prefix("http://") {
        format!("ws://{rest}")
    } else if trimmed.starts_with("wss://") || trimmed.starts_with("ws://") {
        trimmed.to_owned()
    } else {
        return Err(format!("invalid edge url: {trimmed}"));
    };
    Ok(format!("{base}/v1/peer/{host_id}"))
}

fn new_edge_nonce() -> String {
    let mut bytes = [0_u8; 16];
    OsRng.fill_bytes(&mut bytes);
    b64u_encode(&bytes)
}

/// Sign a peer hello with the device key behind `HandshakeSigner`:
/// `"sevn-v1|peer|" || host_id || device_id || ts || "|" || nonce`.
pub fn sign_peer_hello(
    signer: &dyn HandshakeSigner,
    host_id: &str,
    device_id: &str,
    ts: i64,
    nonce: &str,
) -> Result<String, HandshakeError> {
    let signature = signer.sign(peer_hello_message(host_id, device_id, ts, nonce));
    if signature.len() != 64 {
        return Err(HandshakeError::BadSignature);
    }
    Ok(b64u_encode(&signature))
}

/// The JSON `hello` the peer sends to `/v1/peer/<host_id>`.
pub fn peer_hello_frame(
    signer: &dyn HandshakeSigner,
    host_id: &str,
    device_id: &str,
    ts: i64,
) -> Result<Value, HandshakeError> {
    let nonce = new_edge_nonce();
    Ok(json!({
        "t": "hello",
        "device_id": device_id,
        "ts": ts,
        "nonce": nonce,
        "sig": sign_peer_hello(signer, host_id, device_id, ts, &nonce)?,
    }))
}

/// The signed presence query parameters for `GET /v1/presence/<host_id>`.
pub fn presence_query(
    signer: &dyn HandshakeSigner,
    host_id: &str,
    device_id: &str,
    ts: i64,
) -> Result<Value, HandshakeError> {
    let nonce = new_edge_nonce();
    let signature = signer.sign(presence_message(host_id, device_id, ts, &nonce));
    if signature.len() != 64 {
        return Err(HandshakeError::BadSignature);
    }
    Ok(json!({
        "device": device_id,
        "ts": ts,
        "nonce": nonce,
        "sig": b64u_encode(&signature),
    }))
}

/// Answer the host's DTLS-bound `challenge` using the device key callbacks (D3).
pub fn respond_to_challenge(
    signer: &dyn HandshakeSigner,
    nonce: &[u8],
    local_fp: &str,
    remote_fp: &str,
    host_sig: &str,
) -> Result<String, HandshakeError> {
    answer_challenge(signer, nonce, local_fp, remote_fp, host_sig)
}

/// Parse the edge `/v1/turn` JSON response used by the client before opening WebRTC.
pub fn parse_turn_response(
    value: &Value,
) -> Result<TurnCredentials, crate::turn::CredentialsError> {
    TurnCredentials::from_json(value)
}
