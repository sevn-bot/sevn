//! The screen video track: capture -> H.264 -> RTP frames at <= 30 fps (plan 0075 D3).
//!
//! Encoding only advances while a viewer is attached. A peer without a video
//! m-line never attaches, so the encoder does no work and the CPU stays near idle.

use std::time::{Duration, Instant};

use crate::encode::{EncodeError, EncodedFrame, VideoEncoder, default_encoder};
use crate::screen::{CaptureSource, ScreenError};

pub const FRAME_INTERVAL: Duration = Duration::from_micros(33_333);

pub struct VideoTrack {
    source: CaptureSource,
    encoder: Box<dyn VideoEncoder>,
    attached: bool,
    started: Option<Instant>,
    next_due: Option<Instant>,
    frame_index: u64,
    last_frame: Option<EncodedFrame>,
}

impl VideoTrack {
    pub fn new(source: CaptureSource) -> Result<Self, EncodeError> {
        Ok(Self {
            source,
            encoder: default_encoder()?,
            attached: false,
            started: None,
            next_due: None,
            frame_index: 0,
            last_frame: None,
        })
    }

    pub fn from_encoder(source: CaptureSource, encoder: Box<dyn VideoEncoder>) -> Self {
        Self {
            source,
            encoder,
            attached: false,
            started: None,
            next_due: None,
            frame_index: 0,
            last_frame: None,
        }
    }

    pub fn is_attached(&self) -> bool {
        self.attached
    }

    pub fn frames_encoded(&self) -> u64 {
        self.frame_index
    }

    /// Attach a viewer and start capture. A failed start leaves the track detached.
    pub fn attach_viewer(&mut self, now: Instant) -> Result<(), ScreenError> {
        if self.attached {
            return Ok(());
        }
        self.source.viewer_attached()?;
        self.attached = true;
        self.started = Some(now);
        self.next_due = Some(now);
        Ok(())
    }

    pub fn detach_viewer(&mut self) {
        if !self.attached {
            return;
        }
        self.attached = false;
        self.next_due = None;
        self.source.viewer_detached();
    }

    /// Produce the next encoded frame when a viewer is attached and the 30 fps
    /// interval elapsed. `None` means "not yet" or "no viewer".
    pub fn advance(&mut self, now: Instant) -> Option<Result<EncodedFrame, EncodeError>> {
        if !self.attached {
            return None;
        }
        let due = self.next_due?;
        if now < due {
            return None;
        }
        let started = self.started.unwrap_or(now);
        let elapsed_us = now.duration_since(started).as_micros() as u64;
        let timestamp_us = self
            .frame_index
            .saturating_mul(FRAME_INTERVAL.as_micros() as u64);
        let frame = match self
            .source
            .capture(timestamp_us.max(elapsed_us / 1_000 * 1_000))
        {
            Ok(frame) => frame,
            Err(err) => {
                self.next_due = Some(now + FRAME_INTERVAL);
                return Some(Err(EncodeError::Capture(err)));
            }
        };
        let encoded = self.encoder.encode(&frame);
        self.frame_index += 1;
        self.next_due = Some(now + FRAME_INTERVAL);
        match encoded {
            Ok(encoded) => {
                self.last_frame = Some(encoded.clone());
                Some(Ok(encoded))
            }
            Err(err) => Some(Err(err)),
        }
    }

    pub fn last_frame(&self) -> Option<&EncodedFrame> {
        self.last_frame.as_ref()
    }

    /// Push the next due deadline forward without changing the attached state.
    pub fn defer(&mut self, due: Instant) {
        if self.attached {
            self.next_due = Some(due);
        }
    }

    /// Encode one frame immediately regardless of the pacing deadline (selftest).
    pub fn encode_now(&mut self, now: Instant) -> Option<Result<EncodedFrame, EncodeError>> {
        if !self.attached {
            return None;
        }
        self.next_due = Some(now);
        self.advance(now)
    }
}

impl Drop for VideoTrack {
    fn drop(&mut self) {
        // Only release the viewer this track attached; never stop capture another track owns.
        self.detach_viewer();
    }
}
