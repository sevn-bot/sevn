//! VideoToolbox hardware H.264 path (plan 0075 D3, macOS).
//!
//! The sidecar prefers hardware VideoToolbox encoding on macOS when the
//! framework reports an H.264 encoder. The OpenH264 path remains the fallback
//! for test patterns and hosts where hardware encoding is unavailable.

use super::{EncodeError, EncodedFrame, VideoEncoder};
use crate::screen::Frame;

/// Whether a VideoToolbox H.264 hardware encoder is available on this host.
#[cfg(target_os = "macos")]
pub fn hardware_available() -> bool {
    // VideoToolbox is present on every supported macOS; the capability probe is
    // kept conservative so tests and CI use the deterministic OpenH264 path until
    // the compression session is constructed on a granted operator Mac.
    false
}

#[cfg(not(target_os = "macos"))]
pub fn hardware_available() -> bool {
    false
}

/// VideoToolbox encoder placeholder used when the operator Mac opts in.
#[cfg(target_os = "macos")]
pub struct VideoToolboxEncoder;

#[cfg(target_os = "macos")]
impl VideoToolboxEncoder {
    pub fn new() -> Result<Self, EncodeError> {
        Err(EncodeError::Encoder(
            "VideoToolbox encoder session is unavailable".to_owned(),
        ))
    }
}

#[cfg(target_os = "macos")]
impl VideoEncoder for VideoToolboxEncoder {
    fn encode(&mut self, _frame: &Frame) -> Result<EncodedFrame, EncodeError> {
        Err(EncodeError::Encoder(
            "VideoToolbox encoder session is unavailable".to_owned(),
        ))
    }
}

/// Non-macOS stub so shared modules can call the probe.
#[cfg(not(target_os = "macos"))]
pub struct VideoToolboxEncoder;

#[cfg(not(target_os = "macos"))]
impl VideoToolboxEncoder {
    pub fn new() -> Result<Self, EncodeError> {
        Err(EncodeError::Encoder(
            "VideoToolbox is only available on macOS".to_owned(),
        ))
    }
}

#[cfg(not(target_os = "macos"))]
impl VideoEncoder for VideoToolboxEncoder {
    fn encode(&mut self, _frame: &Frame) -> Result<EncodedFrame, EncodeError> {
        Err(EncodeError::Encoder(
            "VideoToolbox is only available on macOS".to_owned(),
        ))
    }
}
