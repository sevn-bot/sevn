//! Canonical handshake and edge-auth byte layouts (plan 0080 D3, D4).
//!
//! Shared by the Python reference, the web signer and Rust so all three pass the vectors in
//! `contracts/vectors/handshake.json` and sign the same edge hello/push/presence messages.

use base64::Engine;
use base64::engine::general_purpose::URL_SAFE_NO_PAD;
use sha2::{Digest, Sha256};
use thiserror::Error;

pub const DTLS_CHALLENGE_PREFIX: &[u8] = b"sevn-v1|chal|";
pub const DTLS_AUTH_PREFIX: &[u8] = b"sevn-v1|auth|";
pub const NONCE_BYTES: usize = 32;
/// The WebSocket close code for every handshake refusal (D3, 0055 D3).
pub const CLOSE_UNAUTHORIZED: u16 = 4001;

#[derive(Debug, Error, PartialEq, Eq, Clone)]
pub enum HandshakeError {
    #[error("bad signature")]
    BadSignature,
    #[error("invalid DTLS fingerprint")]
    InvalidFingerprint,
    #[error("invalid base64url")]
    InvalidEncoding,
    #[error("nonce must be 32 bytes")]
    InvalidNonce,
    #[error("no remote DTLS fingerprint yet")]
    NoRemoteFingerprint,
}

impl HandshakeError {
    /// The close code a refused handshake must send (D3).
    pub fn close_code(&self) -> u16 {
        CLOSE_UNAUTHORIZED
    }
}

pub fn b64u_encode(bytes: &[u8]) -> String {
    URL_SAFE_NO_PAD.encode(bytes)
}

pub fn b64u_decode(text: &str) -> Result<Vec<u8>, HandshakeError> {
    if text.len() % 4 == 1 {
        return Err(HandshakeError::InvalidEncoding);
    }
    URL_SAFE_NO_PAD
        .decode(text)
        .map_err(|_| HandshakeError::InvalidEncoding)
}

/// Canonicalize a DTLS fingerprint: `"sha-256 AB:CD:…"` or hex → 64 lowercase hex chars.
pub fn normalize_fingerprint(input: &str) -> Result<String, HandshakeError> {
    let trimmed = input.trim().to_ascii_lowercase();
    let without_scheme = trimmed
        .strip_prefix("sha-256 ")
        .or_else(|| trimmed.strip_prefix("sha-256:"))
        .unwrap_or(&trimmed);
    let cleaned: String = without_scheme
        .chars()
        .filter(|ch| *ch != ':' && !ch.is_whitespace())
        .collect();
    if cleaned.len() != 64 || !cleaned.chars().all(|ch| ch.is_ascii_hexdigit()) {
        return Err(HandshakeError::InvalidFingerprint);
    }
    Ok(cleaned)
}

fn checked_nonce(nonce: &[u8]) -> Result<&[u8], HandshakeError> {
    if nonce.len() != NONCE_BYTES {
        return Err(HandshakeError::InvalidNonce);
    }
    Ok(nonce)
}

pub fn fingerprint_hex(der: &[u8]) -> String {
    hex::encode(Sha256::digest(der))
}

/// `"sevn-v1|chal|" || nonce || client_fp || host_fp` for the DTLS-bound handshake (D3).
pub fn dtls_challenge_message(
    nonce: &[u8],
    client_fp: &str,
    host_fp: &str,
) -> Result<Vec<u8>, HandshakeError> {
    let mut out = Vec::with_capacity(14 + 32 + 128);
    out.extend_from_slice(DTLS_CHALLENGE_PREFIX);
    out.extend_from_slice(checked_nonce(nonce)?);
    out.extend_from_slice(normalize_fingerprint(client_fp)?.as_bytes());
    out.extend_from_slice(normalize_fingerprint(host_fp)?.as_bytes());
    Ok(out)
}

/// `"sevn-v1|auth|" || nonce || host_fp || client_fp` for the DTLS-bound handshake (D3).
pub fn dtls_auth_message(
    nonce: &[u8],
    host_fp: &str,
    client_fp: &str,
) -> Result<Vec<u8>, HandshakeError> {
    let mut out = Vec::with_capacity(14 + 32 + 128);
    out.extend_from_slice(DTLS_AUTH_PREFIX);
    out.extend_from_slice(checked_nonce(nonce)?);
    out.extend_from_slice(normalize_fingerprint(host_fp)?.as_bytes());
    out.extend_from_slice(normalize_fingerprint(client_fp)?.as_bytes());
    Ok(out)
}

/// Host hello to the edge: `"sevn-v1|edge|" || host_id || ts` (D4).
pub fn host_hello_message(host_id: &str, ts: i64) -> Vec<u8> {
    format!("sevn-v1|edge|{host_id}{ts}").into_bytes()
}

/// Peer hello relayed by the edge: `"sevn-v1|peer|" || host_id || device_id || ts || "|" || nonce` (D4).
pub fn peer_hello_message(host_id: &str, device_id: &str, ts: i64, nonce: &str) -> Vec<u8> {
    format!("sevn-v1|peer|{host_id}{device_id}{ts}|{nonce}").into_bytes()
}

/// Presence query signature: `"sevn-v1|presence|" || host_id || device_id || ts || "|" || nonce` (D4).
pub fn presence_message(host_id: &str, device_id: &str, ts: i64, nonce: &str) -> Vec<u8> {
    format!("sevn-v1|presence|{host_id}{device_id}{ts}|{nonce}").into_bytes()
}

/// Host HTTP auth for `/v1/push` and `/v1/turn`:
/// `"sevn-v1|push|" || host_id || ts || sha256_hex(body)` (plan 0080 D4/D7).
pub fn push_message(host_id: &str, ts: i64, body: &[u8]) -> Vec<u8> {
    let digest = hex::encode(Sha256::digest(body));
    format!("sevn-v1|push|{host_id}{ts}{digest}").into_bytes()
}
