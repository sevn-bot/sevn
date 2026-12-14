//! Unique ids per test, so tests that share the session-bus Secret Service never collide.

use std::collections::hash_map::RandomState;
use std::hash::{BuildHasher, Hasher};
use std::sync::atomic::{AtomicU64, Ordering};

const BASE32: &[u8; 32] = b"abcdefghijklmnopqrstuvwxyz234567";
static COUNTER: AtomicU64 = AtomicU64::new(0);

/// `len` random lowercase base32 characters (`[a-z2-7]`).
pub fn base32_token(len: usize) -> String {
    let state = RandomState::new();
    let mut out = String::with_capacity(len);
    let mut word = 0_u64;
    let mut bits = 0_u32;
    while out.len() < len {
        if bits < 5 {
            let mut hasher = state.build_hasher();
            hasher.write_u64(COUNTER.fetch_add(1, Ordering::Relaxed));
            hasher.write_u32(std::process::id());
            word = hasher.finish();
            bits = 64;
        }
        out.push(char::from(BASE32[(word & 31) as usize]));
        word >>= 5;
        bits -= 5;
    }
    out
}

/// A fresh D3a key id: `dk_` + 26 base32 characters.
pub fn key_id() -> String {
    format!("dk_{}", base32_token(26))
}

/// A fresh host id in the 0055 form `host_` + 26 base32 characters.
pub fn host_id() -> String {
    format!("host_{}", base32_token(26))
}

/// A minimal profile as the web adapter stores it: opaque JSON plus `host_id` and
/// `device_key_id`.
pub fn profile(host_id: &str, key_id: &str) -> serde_json::Value {
    serde_json::json!({
        "host_id": host_id,
        "name": "Mac mini — Küche 🏠",
        "host_pubkey": "G20Z7fcRq1CnvMq0m5JbVKdBQ2e629JF9FmjmfSZSUA",
        "host_pubkey_fp": "8ZGDr7WMEvDM9Zrv25dVBw",
        "transport": "direct",
        "direct_url": "wss://mac.tailnet.ts.net/ws",
        "private_networks": ["100.64.0.0/10"],
        "allow_plain_ws": false,
        "device_id": format!("dev_{host_id}"),
        "device_key_id": key_id,
        "scope": "owner",
    })
}
