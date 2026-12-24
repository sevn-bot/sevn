//! Viewer-gated, newest-frame live capture engine (plan 0075 D3).
//!
//! The engine owns a platform capture stream behind [`CaptureStream`] so unit tests can
//! exercise permission-free lifecycle rules with a fake. The real macOS implementation is
//! a ScreenCaptureKit `SCStream`; no stream or frame is produced while no viewer is attached.

use super::{Frame, ScreenError};

/// The platform stream behind [`LiveCapture`]. `start` begins capture, `stop` releases
/// resources, and `take_latest` returns only the newest frame (older frames are dropped).
pub trait CaptureStream: Send {
    fn start(&mut self) -> Result<(), ScreenError>;
    fn stop(&mut self);
    fn take_latest(&mut self) -> Option<Frame>;
    /// True when the display configuration changed since `start` and must be restarted.
    fn display_changed(&mut self) -> bool {
        false
    }
    /// True when the display is asleep or otherwise suspended.
    fn is_asleep(&self) -> bool {
        false
    }
}

/// Lifecycle wrapper enforcing viewer-only capture, newest-frame delivery, display-change
/// restarts, sleep/wake, and deterministic stop.
pub struct LiveCapture<S: CaptureStream> {
    stream: S,
    viewer: bool,
    running: bool,
    suspended: bool,
    last: Option<Frame>,
}

impl<S: CaptureStream> LiveCapture<S> {
    pub fn new(stream: S) -> Self {
        Self {
            stream,
            viewer: false,
            running: false,
            suspended: false,
            last: None,
        }
    }

    pub fn is_running(&self) -> bool {
        self.running
    }

    pub fn stream(&self) -> &S {
        &self.stream
    }

    pub fn stream_mut(&mut self) -> &mut S {
        &mut self.stream
    }

    pub fn is_viewer_attached(&self) -> bool {
        self.viewer
    }

    pub fn viewer_attached(&mut self) -> Result<(), ScreenError> {
        self.viewer = true;
        if !self.suspended {
            self.ensure_running()?;
        }
        Ok(())
    }

    pub fn viewer_detached(&mut self) {
        self.viewer = false;
        self.stop_running();
    }

    /// Display reconfiguration (resolution/arrangement change): restart with fresh config.
    pub fn display_changed(&mut self) -> Result<(), ScreenError> {
        self.stop_running();
        if self.viewer && !self.suspended {
            self.ensure_running()?;
        }
        Ok(())
    }

    pub fn sleep(&mut self) {
        self.suspended = true;
        self.stop_running();
    }

    pub fn wake(&mut self) -> Result<(), ScreenError> {
        self.suspended = false;
        if self.viewer {
            self.ensure_running()?;
        }
        Ok(())
    }

    pub fn stop(&mut self) {
        self.viewer = false;
        self.suspended = false;
        self.stop_running();
    }

    /// Return the newest frame when a viewer is attached; never touches capture without one.
    pub fn capture(&mut self, timestamp_us: u64) -> Result<Frame, ScreenError> {
        if !self.viewer || self.suspended {
            return Err(ScreenError::Capture(
                "screen capture is paused without a viewer".to_owned(),
            ));
        }
        self.ensure_running()?;
        if self.stream.is_asleep() {
            self.stop_running();
            self.suspended = true;
            return Err(ScreenError::Capture("the display is asleep".to_owned()));
        }
        if self.stream.display_changed() {
            self.stop_running();
            self.ensure_running()?;
        }
        if let Some(frame) = self.stream.take_latest() {
            self.last = Some(frame);
        }
        let mut frame = self
            .last
            .clone()
            .ok_or_else(|| ScreenError::Capture("no frame captured yet".to_owned()))?;
        frame.timestamp_us = timestamp_us;
        Ok(frame)
    }

    fn ensure_running(&mut self) -> Result<(), ScreenError> {
        if self.running {
            return Ok(());
        }
        self.stream.start()?;
        self.running = true;
        Ok(())
    }

    fn stop_running(&mut self) {
        if self.running {
            self.stream.stop();
            self.running = false;
        }
        self.last = None;
    }
}

impl<S: CaptureStream> Drop for LiveCapture<S> {
    fn drop(&mut self) {
        self.stop();
    }
}
