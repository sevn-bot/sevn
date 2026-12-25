//! Video media negotiation for sevn-link peers (plan 0075 D2, D3).
//!
//! The video track is H.264 constrained baseline (fixed RTX payload types) so
//! both the web browser and the Apple VideoToolbox client decode the same track.

use str0m::RtcConfig;

pub const H264_PT: u8 = 108;
pub const H264_RTX_PT: u8 = 109;
pub const H264_PROFILE_LEVEL_ID: u32 = 0x0042_e01f;

/// Configure a str0m RTC instance with only the H.264 video codec plus RTP.
pub fn configure(builder: RtcConfig) -> RtcConfig {
    let mut builder = builder.clear_codecs();
    builder.codec_config().add_h264(
        H264_PT.into(),
        Some(H264_RTX_PT.into()),
        true,
        H264_PROFILE_LEVEL_ID,
    );
    builder
}

/// The stable name of the track offered by the sidecar.
pub fn track_stream_id() -> &'static str {
    "screen"
}
