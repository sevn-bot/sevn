//! H.264 access-unit handling for the client video track (plan 0068 D4).
//!
//! str0m depacketizes RTP into Annex-B frames; this module normalizes each
//! access unit to 4-byte Annex-B NAL units, converts the 90 kHz RTP clock to
//! microseconds relative to the first frame, and flags IDR frames for
//! VideoToolbox.

use std::sync::Arc;

use str0m::media::MediaTime;

use crate::client::VideoListener;

#[derive(Debug, Default)]
pub struct VideoReceiver {
    base_timestamp: Option<u64>,
}

impl VideoReceiver {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn push(
        &mut self,
        listener: &Arc<dyn VideoListener>,
        time: MediaTime,
        data: &[u8],
        keyframe: bool,
    ) {
        let nal_units = normalize_annexb(data);
        if nal_units.is_empty() {
            return;
        }
        let base = *self.base_timestamp.get_or_insert_with(|| time.numer());
        let delta = time.numer().wrapping_sub(base);
        let denom = u64::from(time.denom().max(1));
        let timestamp_us = delta.saturating_mul(1_000_000) / denom;
        let keyframe = keyframe || contains_idr(&nal_units);
        listener.on_frame(nal_units, timestamp_us, keyframe);
    }
}

/// Split an Annex-B byte stream into NAL units and join them with four-byte
/// start codes. Three-byte start codes are accepted and normalized.
pub fn normalize_annexb(data: &[u8]) -> Vec<u8> {
    let mut out = Vec::with_capacity(data.len() + 4);
    let mut nal_start: Option<usize> = None;
    let mut index = 0;
    while index + 3 <= data.len() {
        if data[index] == 0 && data[index + 1] == 0 && data[index + 2] == 1 {
            let code_start = if index > 0 && data[index - 1] == 0 {
                index - 1
            } else {
                index
            };
            if let Some(start) = nal_start
                && code_start > start
            {
                out.extend_from_slice(&[0, 0, 0, 1]);
                out.extend_from_slice(&data[start..code_start]);
            }
            nal_start = Some(index + 3);
            index += 3;
        } else {
            index += 1;
        }
    }
    if let Some(start) = nal_start {
        if data.len() > start {
            out.extend_from_slice(&[0, 0, 0, 1]);
            out.extend_from_slice(&data[start..]);
        }
    } else if !data.is_empty() {
        out.extend_from_slice(&[0, 0, 0, 1]);
        out.extend_from_slice(data);
    }
    out
}

pub fn contains_idr(annexb: &[u8]) -> bool {
    let mut index = 0;
    while index + 3 <= annexb.len() {
        if annexb[index] == 0 && annexb[index + 1] == 0 && annexb[index + 2] == 1 {
            let header = if index + 3 < annexb.len() {
                index + 3
            } else {
                index
            };
            if let Some(byte) = annexb.get(header)
                && byte & 0x1f == 5
            {
                return true;
            }
            index += 3;
        } else {
            index += 1;
        }
    }
    false
}
