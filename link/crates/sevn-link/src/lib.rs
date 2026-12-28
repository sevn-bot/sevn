//! sevn-link: local WebRTC sidecar for sevn (plan 0065).

// Plan 0080 W0.4 pins the device push crypto crates for client mode.
use crypto_box as _;
use x25519_dalek as _;

pub mod bridge;
pub mod channels;
pub mod client;
pub mod config;
pub mod edge_host;
pub mod handshake;
pub mod metrics;
pub mod peer;
pub mod signal;
pub mod turn;
