//! The screen video track: capture -> H.264 -> RTP frames at <= 30 fps (plan 0075 D3).
//!
//! Encoding only advances while a viewer is attached. A peer without a video
//! m-line never attaches, so the encoder does no work and the CPU stays near idle.

use std::time::{Duration, Instant};

use crate::encode::{EncodeError, EncodedFrame, VideoEncoder, default_encoder};
use crate::screen::{CaptureSource, ScreenError};

pub const FRAME_INTERVAL: Duration = Duration::from_micros(33_333);

/// How long capture or encoding may keep failing before the view counts as lost.
pub const CAPTURE_LOST_AFTER: Duration = Duration::from_secs(5);

pub struct VideoTrack {
    source: CaptureSource,
    encoder: Box<dyn VideoEncoder>,
    attached: bool,
    started: Option<Instant>,
    next_due: Option<Instant>,
    failing_since: Option<Instant>,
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
            failing_since: None,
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
            failing_since: None,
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
        // Keep the first start: receivers drop frames whose timestamps go backwards.
        self.started.get_or_insert(now);
        self.failing_since = None;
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
                if matches!(err, ScreenError::Asleep) {
                    self.failing_since = None;
                } else {
                    self.failing_since.get_or_insert(now);
                }
                self.next_due = Some(now + FRAME_INTERVAL);
                return Some(Err(EncodeError::Capture(err)));
            }
        };
        let encoded = self.encoder.encode(&frame);
        self.frame_index += 1;
        self.next_due = Some(now + FRAME_INTERVAL);
        match encoded {
            Ok(encoded) => {
                self.failing_since = None;
                self.last_frame = Some(encoded.clone());
                Some(Ok(encoded))
            }
            Err(err) => {
                self.failing_since.get_or_insert(now);
                Some(Err(err))
            }
        }
    }

    /// Whether `err` means this view will not recover: capture was ended, or no frame was
    /// produced for [`CAPTURE_LOST_AFTER`]. A sleeping display is never lost.
    pub fn is_lost(&self, now: Instant, err: &EncodeError) -> bool {
        matches!(err, EncodeError::Capture(ScreenError::Stopped(_)))
            || self
                .failing_since
                .is_some_and(|since| now.duration_since(since) >= CAPTURE_LOST_AFTER)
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
