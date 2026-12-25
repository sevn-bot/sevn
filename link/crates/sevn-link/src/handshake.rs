//! DTLS-bound handshake signing/verification for sevn-link (plan 0080 D3).
//!
//! Signatures cover the session nonce and **both DTLS certificate fingerprints taken from
//! the local DTLS stack** (`Rtc::direct_api().local_dtls_fingerprint()` and the peer
//! certificate fingerprint str0m records after verifying DTLS), never a fingerprint parsed
//! out of SDP. Refusals carry close code 4001.

use ed25519_dalek::{Signature, Signer, SigningKey, Verifier, VerifyingKey};
use sha2::{Digest, Sha256};
use str0m::Rtc;
use str0m::crypto::Fingerprint;

pub use sevn_link_proto::handshake::{
    CLOSE_UNAUTHORIZED, DTLS_AUTH_PREFIX, DTLS_CHALLENGE_PREFIX, HandshakeError, NONCE_BYTES,
    b64u_decode, b64u_encode, dtls_auth_message, dtls_challenge_message, host_hello_message,
    normalize_fingerprint, peer_hello_message, presence_message, push_message,
};

use crate::client::HandshakeSigner;

/// The SHA-256 fingerprint bytes of a certificate as lowercase hex (64 chars).
pub fn fingerprint_hex(cert_der: &[u8]) -> String {
    hex::encode(Sha256::digest(cert_der))
}

fn fingerprint_of_stack(fp: &Fingerprint) -> Result<String, HandshakeError> {
    if !fp.hash_func.eq_ignore_ascii_case("sha-256") || fp.bytes.len() != 32 {
        return Err(HandshakeError::InvalidFingerprint);
    }
    Ok(hex::encode(&fp.bytes))
}

/// Both DTLS fingerprints read from the local str0m stack (never from SDP).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct DtlsFingerprints {
    /// This side's local certificate fingerprint (lowercase hex).
    pub local: String,
    /// The remote peer's certificate fingerprint as seen by the DTLS stack (lowercase hex).
    pub remote: String,
}

/// Read the DTLS fingerprints after the DTLS handshake completed.
pub fn fingerprints_from_rtc(rtc: &mut Rtc) -> Result<DtlsFingerprints, HandshakeError> {
    let (local_fp, remote_fp) = {
        let direct = rtc.direct_api();
        (
            direct.local_dtls_fingerprint().clone(),
            direct.remote_dtls_fingerprint().cloned(),
        )
    };
    let local = fingerprint_of_stack(&local_fp)?;
    let remote = remote_fp.ok_or(HandshakeError::NoRemoteFingerprint)?;
    Ok(DtlsFingerprints {
        local,
        remote: fingerprint_of_stack(&remote)?,
    })
}

fn signing_key(seed: &[u8; 32]) -> SigningKey {
    SigningKey::from_bytes(seed)
}

pub fn sign_challenge(
    seed: &[u8; 32],
    nonce: &[u8],
    client_fp: &str,
    host_fp: &str,
) -> Result<String, HandshakeError> {
    let message = dtls_challenge_message(nonce, client_fp, host_fp)?;
    let signature: Signature = signing_key(seed).sign(&message);
    Ok(b64u_encode(&signature.to_bytes()))
}

pub fn verify_challenge(
    host_pubkey: &[u8; 32],
    nonce: &[u8],
    client_fp: &str,
    host_fp: &str,
    host_sig: &str,
) -> Result<(), HandshakeError> {
    let message = dtls_challenge_message(nonce, client_fp, host_fp)?;
    verify_bytes(host_pubkey, &message, host_sig)
}

pub fn sign_auth(
    seed: &[u8; 32],
    nonce: &[u8],
    host_fp: &str,
    client_fp: &str,
) -> Result<String, HandshakeError> {
    let message = dtls_auth_message(nonce, host_fp, client_fp)?;
    let signature: Signature = signing_key(seed).sign(&message);
    Ok(b64u_encode(&signature.to_bytes()))
}

pub fn verify_auth(
    device_pubkey: &[u8; 32],
    nonce: &[u8],
    host_fp: &str,
    client_fp: &str,
    device_sig: &str,
) -> Result<(), HandshakeError> {
    let message = dtls_auth_message(nonce, host_fp, client_fp)?;
    verify_bytes(device_pubkey, &message, device_sig)
}

fn verify_bytes(
    pubkey: &[u8; 32],
    message: &[u8],
    signature_b64: &str,
) -> Result<(), HandshakeError> {
    let raw = b64u_decode(signature_b64)?;
    let signature = Signature::from_slice(&raw).map_err(|_| HandshakeError::BadSignature)?;
    let key = VerifyingKey::from_bytes(pubkey).map_err(|_| HandshakeError::BadSignature)?;
    key.verify(message, &signature)
        .map_err(|_| HandshakeError::BadSignature)
}

/// Client mode (0068 `HandshakeSigner` callbacks): verify the host signature over the
/// challenge bytes, then sign the auth bytes with the device key. A failure is a 4001.
pub fn answer_challenge(
    signer: &dyn HandshakeSigner,
    nonce: &[u8],
    local_fp: &str,
    remote_fp: &str,
    host_sig: &str,
) -> Result<String, HandshakeError> {
    let challenge = dtls_challenge_message(nonce, local_fp, remote_fp)?;
    let signature = b64u_decode(host_sig)?;
    if !signer.verify_host(challenge, signature) {
        return Err(HandshakeError::BadSignature);
    }
    let auth = dtls_auth_message(nonce, remote_fp, local_fp)?;
    let signed = signer.sign(auth);
    if signed.len() != 64 {
        return Err(HandshakeError::BadSignature);
    }
    Ok(b64u_encode(&signed))
}

/// Host mode: verify the device's `auth` signature over its DTLS fingerprints.
pub fn verify_device_auth(
    device_pubkey: &[u8; 32],
    nonce: &[u8],
    local_fp: &str,
    remote_fp: &str,
    device_sig: &str,
) -> Result<(), HandshakeError> {
    verify_auth(device_pubkey, nonce, local_fp, remote_fp, device_sig)
}
