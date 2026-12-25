//! VideoToolbox hardware H.264 encoding path (plan 0075 D3, macOS).
//!
//! VideoToolbox emits length-prefixed (AVCC) access units and carries the
//! SPS/PPS parameter sets in the sample buffer's format description. The
//! encoder normalizes each access unit to 4-byte Annex-B start codes and
//! prefixes the parameter sets on keyframes so the same VideoToolbox decoder
//! in `SevnKit/Link/LinkVideo` and the browser decode the track.

use super::{EncodeError, EncodedFrame, VideoEncoder};
use crate::screen::Frame;

/// Convert packed RGB8 rows into a BGRA surface with an explicit row stride.
///
/// IOSurface byte-per-row is often padded beyond `width * 4`; every output row
/// must start at `row * stride`, and the padding bytes are left untouched.
pub fn fill_bgra_rows(frame: &Frame, stride: usize, bytes: &mut [u8]) -> Result<(), EncodeError> {
    let width = frame.width as usize;
    let height = frame.height as usize;
    let row_bytes = width
        .checked_mul(4)
        .ok_or_else(|| EncodeError::Encoder("frame row is too large".to_owned()))?;
    let needed = stride
        .checked_mul(height)
        .ok_or_else(|| EncodeError::Encoder("IOSurface size overflow".to_owned()))?;
    if width == 0 || height == 0 || stride < row_bytes || bytes.len() < needed {
        return Err(EncodeError::Encoder(
            "IOSurface layout does not fit the frame".to_owned(),
        ));
    }
    if frame.rgb.len() != width * height * 3 {
        return Err(EncodeError::Encoder(
            "RGB buffer does not match frame dimensions".to_owned(),
        ));
    }
    for row in 0..height {
        let source = &frame.rgb[row * width * 3..(row + 1) * width * 3];
        let target = &mut bytes[row * stride..row * stride + row_bytes];
        let (samples, _) = source.as_chunks::<3>();
        let (pixels, _) = target.as_chunks_mut::<4>();
        for (rgb, pixel) in samples.iter().zip(pixels.iter_mut()) {
            pixel[0] = rgb[2];
            pixel[1] = rgb[1];
            pixel[2] = rgb[0];
            pixel[3] = 0xff;
        }
    }
    Ok(())
}

#[cfg(target_os = "macos")]
mod imp {
    use apple_cf::cm::CMTime;
    use apple_cf::iosurface::{IOSurface, IOSurfaceLockOptions};
    use videotoolbox::prelude::{Codec, CompressionSession, FrameProperties, ProfileLevel};

    use super::{EncodeError, EncodedFrame, Frame, VideoEncoder};
    use crate::encode::videotoolbox::fill_bgra_rows;

    pub fn hardware_available() -> bool {
        true
    }

    pub struct VideoToolboxEncoder {
        session: Option<CompressionSession>,
        surface: Option<IOSurface>,
        width: usize,
        height: usize,
        frame_index: i64,
        parameter_sets: Vec<Vec<u8>>,
    }

    impl VideoToolboxEncoder {
        pub fn new() -> Result<Self, EncodeError> {
            Ok(Self {
                session: None,
                surface: None,
                width: 0,
                height: 0,
                frame_index: 0,
                parameter_sets: Vec::new(),
            })
        }

        fn prepare(&mut self, width: usize, height: usize) -> Result<(), EncodeError> {
            if self.session.is_some() && self.width == width && self.height == height {
                return Ok(());
            }
            let session = CompressionSession::builder(width as i32, height as i32, Codec::H264)
                .with_real_time(true)
                .with_average_bit_rate(6_000_000)
                .with_expected_frame_rate(30.0)
                .with_max_keyframe_interval(30)
                .with_profile_level(ProfileLevel::H264ConstrainedBaselineAutoLevel)
                .build()
                .map_err(|err| EncodeError::Encoder(err.to_string()))?;
            let surface = IOSurface::create(width, height, u32::from_be_bytes(*b"BGRA"), 4)
                .ok_or_else(|| EncodeError::Encoder("could not allocate IOSurface".to_owned()))?;
            self.session = Some(session);
            self.surface = Some(surface);
            self.width = width;
            self.height = height;
            self.frame_index = 0;
            Ok(())
        }

        fn fill(&mut self, frame: &Frame) -> Result<(), EncodeError> {
            let surface = self
                .surface
                .as_ref()
                .ok_or_else(|| EncodeError::Encoder("IOSurface is not ready".to_owned()))?;
            let mut guard = surface.lock(IOSurfaceLockOptions::NONE).map_err(|status| {
                EncodeError::Encoder(format!("IOSurface lock failed: {status}"))
            })?;
            let stride = guard.bytes_per_row();
            // SAFETY: the freshly filled surface is not shared with another writer.
            let bytes = unsafe { guard.as_slice_mut() }.ok_or_else(|| {
                EncodeError::Encoder("IOSurface buffer is unavailable".to_owned())
            })?;
            fill_bgra_rows(frame, stride, bytes)
        }
    }

    impl VideoEncoder for VideoToolboxEncoder {
        fn encode(&mut self, frame: &Frame) -> Result<EncodedFrame, EncodeError> {
            let width = frame.width as usize;
            let height = frame.height as usize;
            if width < 2 || height < 2 || !width.is_multiple_of(2) || !height.is_multiple_of(2) {
                return Err(EncodeError::Encoder(
                    "frame dimensions must be positive even pixels".to_owned(),
                ));
            }
            if frame.rgb.len() != width * height * 3 {
                return Err(EncodeError::Encoder(
                    "RGB buffer does not match frame dimensions".to_owned(),
                ));
            }
            self.prepare(width, height)?;
            self.fill(frame)?;
            let session = self
                .session
                .as_ref()
                .ok_or_else(|| EncodeError::Encoder("encoder is not ready".to_owned()))?;
            let surface = self
                .surface
                .as_ref()
                .ok_or_else(|| EncodeError::Encoder("IOSurface is not ready".to_owned()))?;
            let timestamp = CMTime::new(self.frame_index, 30);
            self.frame_index += 1;
            let encoded = session
                .encode_with_properties(surface, timestamp, FrameProperties::new())
                .map_err(|err| EncodeError::Encoder(err.to_string()))?;
            if let Some(sample) = encoded.cm_sample_buffer()
                && let Some(format) = sample.format_description()
                && let Ok(sets) = format.video_parameter_sets()
            {
                self.parameter_sets = sets.parameter_sets;
            }
            let (data, keyframe) = avcc_to_annexb(&encoded.data, &self.parameter_sets);
            Ok(EncodedFrame {
                data,
                keyframe,
                timestamp_us: frame.timestamp_us,
            })
        }
    }

    fn avcc_to_annexb(data: &[u8], parameter_sets: &[Vec<u8>]) -> (Vec<u8>, bool) {
        let mut units: Vec<&[u8]> = Vec::new();
        let mut offset = 0;
        while offset + 4 <= data.len() {
            let len = u32::from_be_bytes([
                data[offset],
                data[offset + 1],
                data[offset + 2],
                data[offset + 3],
            ]) as usize;
            offset += 4;
            if len == 0 || offset + len > data.len() {
                break;
            }
            units.push(&data[offset..offset + len]);
            offset += len;
        }
        let keyframe = units
            .iter()
            .any(|unit| unit.first().is_some_and(|byte| byte & 0x1f == 5));
        let mut out = Vec::with_capacity(data.len() + 128);
        if keyframe {
            for parameter in parameter_sets {
                out.extend_from_slice(&[0, 0, 0, 1]);
                out.extend_from_slice(parameter);
            }
        }
        for unit in units {
            out.extend_from_slice(&[0, 0, 0, 1]);
            out.extend_from_slice(unit);
        }
        (out, keyframe)
    }
}

#[cfg(target_os = "macos")]
pub use imp::{VideoToolboxEncoder, hardware_available};

#[cfg(not(target_os = "macos"))]
pub fn hardware_available() -> bool {
    false
}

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
