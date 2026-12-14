//! `contracts/vectors/handshake_ws.json` (plan 0055 D3): the bytes every signer must match.

use std::path::PathBuf;

use base64::engine::general_purpose::URL_SAFE_NO_PAD;
use base64::Engine as _;
use serde::Deserialize;

#[derive(Debug, Deserialize)]
pub struct Vectors {
    pub device: Device,
    pub host: Host,
    pub cases: Vec<Case>,
}

#[derive(Debug, Deserialize)]
pub struct Device {
    pub seed_hex: String,
    pub pubkey: String,
}

#[derive(Debug, Deserialize)]
pub struct Host {
    pub pubkey: String,
    pub pubkey_fp: String,
}

#[derive(Debug, Deserialize)]
pub struct Case {
    pub name: String,
    pub auth_message_hex: String,
    pub device_sig: String,
}

pub fn path() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../../contracts/vectors/handshake_ws.json")
}

pub fn load() -> Vectors {
    let text = std::fs::read_to_string(path()).expect("read contracts/vectors/handshake_ws.json");
    serde_json::from_str(&text).expect("parse the handshake vectors")
}

impl Vectors {
    pub fn device_seed(&self) -> [u8; 32] {
        let bytes = hex::decode(&self.device.seed_hex).expect("seed_hex is hex");
        bytes.try_into().expect("the device seed is 32 bytes")
    }
}

impl Case {
    pub fn auth_message(&self) -> Vec<u8> {
        hex::decode(&self.auth_message_hex).expect("auth_message_hex is hex")
    }
}

/// Base64url without padding (the 0055 wire form).
pub fn b64u(bytes: &[u8]) -> String {
    URL_SAFE_NO_PAD.encode(bytes)
}

/// Strict base64url-without-padding decode.
pub fn unb64u(text: &str) -> Vec<u8> {
    URL_SAFE_NO_PAD
        .decode(text)
        .unwrap_or_else(|error| panic!("{text:?} is not base64url without padding: {error}"))
}
