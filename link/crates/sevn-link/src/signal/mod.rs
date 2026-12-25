//! Signal dispatch for sevn-link peers (plan 0065 W3.1).
//!
//! `signal` frames carry WebRTC signalling JSON keyed by `conn_id`. `local.rs`
//! implements the SDP/ICE exchange for the WS-session local path (D4, D5).

use serde::{Deserialize, Serialize};
use serde_json::Value;
use str0m::Rtc;
use str0m::channel::ChannelId;
use thiserror::Error;

pub mod edge;
pub mod local;
pub mod media;

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case")]
pub enum PeerSignal {
    Offer {
        sdp: String,
    },
    Answer {
        sdp: String,
        #[serde(default)]
        candidates: Vec<String>,
    },
    Candidate {
        candidate: String,
        #[serde(default)]
        sdp_mid: Option<String>,
        #[serde(default)]
        sdp_mline_index: Option<u16>,
    },
    Close {
        #[serde(default = "default_close_code")]
        code: u16,
        #[serde(default)]
        reason: String,
    },
}

fn default_close_code() -> u16 {
    1000
}

#[derive(Debug, Error, PartialEq, Eq)]
pub enum SignalError {
    #[error("invalid signal json: {0}")]
    Json(String),
    #[error("signalling failed: {0}")]
    Failed(String),
}

#[derive(Debug, Clone)]
pub struct CreatedChannel {
    pub our_id: Option<u16>,
    pub label: String,
    pub id: ChannelId,
}

#[derive(Debug)]
pub enum Outcome {
    Answer {
        sdp: String,
        candidates: Vec<String>,
        channels: Vec<CreatedChannel>,
    },
    Applied,
    Close {
        code: u16,
        reason: String,
    },
    Ignored,
}

pub fn parse_signal(value: &Value) -> Result<PeerSignal, SignalError> {
    serde_json::from_value(value.clone()).map_err(|err| SignalError::Json(err.to_string()))
}

/// Dispatch one signalling value by its `kind`.
pub fn dispatch(
    rtc: &mut Rtc,
    value: &Value,
    candidates: &[String],
    already_open: bool,
) -> Result<Outcome, SignalError> {
    match parse_signal(value)? {
        PeerSignal::Offer { sdp } => {
            let answer_sdp = local::accept_offer(rtc, &sdp)?;
            let channels = if already_open {
                Vec::new()
            } else {
                local::create_fixed_channels(rtc)
            };
            Ok(Outcome::Answer {
                sdp: answer_sdp,
                candidates: candidates.to_vec(),
                channels,
            })
        }
        PeerSignal::Candidate { candidate, .. } => {
            if let Err(err) = local::add_candidate(rtc, &candidate) {
                tracing::warn!(error = %err, "ignoring malformed candidate");
            }
            Ok(Outcome::Applied)
        }
        PeerSignal::Close { code, reason } => Ok(Outcome::Close { code, reason }),
        PeerSignal::Answer { .. } => Ok(Outcome::Ignored),
    }
}
