//! OpenH264 baseline encoder (Linux and test-pattern path, plan 0075 D3).

use openh264::encoder::{
    BitRate, Encoder, EncoderConfig, FrameRate, FrameType, IntraFramePeriod, Profile,
    RateControlMode,
};
use openh264::formats::{RgbSliceU8, YUVBuffer};

use super::{EncodeError, EncodedFrame, VideoEncoder};
use crate::screen::Frame;

pub struct OpenH264Encoder {
    encoder: Encoder,
}

impl OpenH264Encoder {
    pub fn new() -> Result<Self, EncodeError> {
        let config = EncoderConfig::new()
            .bitrate(BitRate::from_bps(6_000_000))
            .max_frame_rate(FrameRate::from_hz(30.0))
            .rate_control_mode(RateControlMode::Bitrate)
            .profile(Profile::Baseline)
            .intra_frame_period(IntraFramePeriod::from_num_frames(30))
            .num_threads(1);
        let encoder = Encoder::with_api_config(openh264::OpenH264API::from_source(), config)
            .map_err(|err| EncodeError::Encoder(err.to_string()))?;
        Ok(Self { encoder })
    }
}

impl VideoEncoder for OpenH264Encoder {
    fn encode(&mut self, frame: &Frame) -> Result<EncodedFrame, EncodeError> {
        let width = frame.width as usize;
        let height = frame.height as usize;
        if width < 2 || height < 2 || !width.is_multiple_of(2) || !height.is_multiple_of(2) {
            return Err(EncodeError::Encoder(
                "frame dimensions must be positive even pixels".to_owned(),
            ));
        }
        let expected = width
            .checked_mul(height)
            .and_then(|pixels| pixels.checked_mul(3))
            .ok_or_else(|| EncodeError::Encoder("frame is too large".to_owned()))?;
        if frame.rgb.len() != expected {
            return Err(EncodeError::Encoder(format!(
                "RGB buffer size {} does not match {}x{}",
                frame.rgb.len(),
                width,
                height
            )));
        }
        let rgb = RgbSliceU8::new(&frame.rgb, (width, height));
        let yuv = YUVBuffer::from_rgb8_source(rgb);
        let bitstream = self
            .encoder
            .encode(&yuv)
            .map_err(|err| EncodeError::Encoder(err.to_string()))?;
        let keyframe = matches!(bitstream.frame_type(), FrameType::IDR | FrameType::I);
        let data = bitstream.to_vec();
        Ok(EncodedFrame {
            data,
            keyframe,
            timestamp_us: frame.timestamp_us,
        })
    }
}
