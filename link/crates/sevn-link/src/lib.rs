//! sevn-link: local WebRTC sidecar for sevn (plan 0065).

// Plan 0080 W0.4 pins the device push crypto crates for client mode.
use crypto_box as _;
use x25519_dalek as _;

pub mod bridge;
pub mod channels;
pub mod client;
pub mod config;
pub mod edge_host;
pub mod encode;
pub mod handshake;
pub mod input;
pub mod metrics;
pub mod peer;
mod peer_net;
pub mod screen;
pub mod selftest;
pub mod signal;
pub mod turn;
pub mod video_track;
