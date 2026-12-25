//! H.264 access-unit encoders for captured frames (plan 0075 D3).

use crate::screen::{Frame, ScreenError};

pub mod openh264;
pub mod videotoolbox;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct EncodedFrame {
    pub data: Vec<u8>,
    pub keyframe: bool,
    pub timestamp_us: u64,
}

#[derive(Debug, thiserror::Error)]
pub enum EncodeError {
    #[error("capture: {0}")]
    Capture(#[from] ScreenError),
    #[error("encode: {0}")]
    Encoder(String),
}

pub trait VideoEncoder: Send {
    fn encode(&mut self, frame: &Frame) -> Result<EncodedFrame, EncodeError>;
}

/// The encoder used by the sidecar: VideoToolbox on macOS when available, OpenH264 otherwise
/// (and for the deterministic test pattern on every platform).
pub fn default_encoder() -> Result<Box<dyn VideoEncoder>, EncodeError> {
    #[cfg(target_os = "macos")]
    if videotoolbox::hardware_available()
        && let Ok(encoder) = videotoolbox::VideoToolboxEncoder::new()
    {
        return Ok(Box::new(encoder));
    }
    let _ = videotoolbox::hardware_available();
    Ok(Box::new(openh264::OpenH264Encoder::new()?))
}
