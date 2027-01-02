//! Viewer-gated, newest-frame live capture engine (plan 0075 D3).
//!
//! The engine owns a platform capture stream behind [`CaptureStream`] so unit tests can
//! exercise permission-free lifecycle rules with a fake. The real macOS implementation is
//! a ScreenCaptureKit `SCStream`; no stream or frame is produced while no viewer is attached.
//! Viewers are counted, so one peer closing or detaching never stops another peer's video.

use std::time::{Duration, Instant};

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
    /// Why the platform ended the running stream, if it did.
    fn stop_reason(&self) -> Option<String> {
        None
    }
    /// True when a person ended the stream ("Stop Sharing"), not the system.
    fn stopped_by_user(&self) -> bool {
        false
    }
}

/// Lifecycle wrapper enforcing viewer-only capture, newest-frame delivery, display-change
/// restarts, sleep/wake recovery, and deterministic stop.
pub struct LiveCapture<S: CaptureStream> {
    stream: S,
    viewers: usize,
    running: bool,
    sleeping: bool,
    last: Option<Frame>,
    /// Set when the platform ended the stream. Someone may have pressed "Stop Sharing",
    /// so only a new viewer starts capture again.
    ended: Option<String>,
}

impl<S: CaptureStream> LiveCapture<S> {
    pub fn new(stream: S) -> Self {
        Self {
            stream,
            viewers: 0,
            running: false,
            sleeping: false,
            last: None,
            ended: None,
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

    pub fn viewer_count(&self) -> usize {
        self.viewers
    }

    pub fn is_viewer_attached(&self) -> bool {
        self.viewers > 0
    }

    pub fn viewer_attached(&mut self) -> Result<(), ScreenError> {
        if self.sleeping || self.stream.is_asleep() {
            return Err(ScreenError::Asleep);
        }
        if self.stream.stop_reason().is_some() {
            self.stop_running();
        }
        self.ended = None;
        self.viewers += 1;
        if let Err(err) = self.ensure_running() {
            self.viewers = self.viewers.saturating_sub(1);
            if self.viewers == 0 {
                self.stop_running();
            }
            return Err(err);
        }
        Ok(())
    }

    pub fn viewer_detached(&mut self) {
        self.viewers = self.viewers.saturating_sub(1);
        if self.viewers == 0 {
            self.stop_running();
        }
    }

    /// Display reconfiguration (resolution/arrangement change): restart with fresh config.
    pub fn display_changed(&mut self) -> Result<(), ScreenError> {
        self.note_end();
        self.stop_running();
        if self.may_run() {
            self.ensure_running()?;
        }
        Ok(())
    }

    pub fn sleep(&mut self) {
        self.sleeping = true;
        self.note_end();
        self.stop_running();
    }

    pub fn wake(&mut self) -> Result<(), ScreenError> {
        self.sleeping = false;
        if self.may_run() {
            self.ensure_running()?;
        }
        Ok(())
    }

    pub fn stop(&mut self) {
        self.viewers = 0;
        self.sleeping = false;
        self.stop_running();
    }

    /// Return the newest frame when a viewer is attached; never touches capture without one.
    ///
    /// A display that was observed asleep stops the stream; once `is_asleep()` is false again
    /// the next capture restarts the stream without any external wake signal.
    pub fn capture(&mut self, timestamp_us: u64) -> Result<Frame, ScreenError> {
        if self.viewers == 0 {
            return Err(ScreenError::Capture(
                "screen capture is paused without a viewer".to_owned(),
            ));
        }
        let changed = self.running && self.stream.display_changed();
        self.note_end();
        if let Some(reason) = &self.ended {
            return Err(ScreenError::Stopped(reason.clone()));
        }
        if self.sleeping || self.stream.is_asleep() {
            self.stop_running();
            return Err(ScreenError::Asleep);
        }
        if changed {
            self.stop_running();
        }
        self.ensure_running()?;
        if let Some(frame) = self.stream.take_latest() {
            self.last = Some(frame);
        }
        let mut frame = self.last.clone().ok_or(ScreenError::NoFrameYet)?;
        frame.timestamp_us = timestamp_us;
        Ok(frame)
    }

    /// Remember why the platform ended the stream before anything stops it, because
    /// stopping clears the reason and the next start would share the screen again.
    ///
    /// The system also ends streams when the display sleeps; those resume on wake.
    fn note_end(&mut self) {
        if !self.running {
            return;
        }
        let Some(reason) = self.stream.stop_reason() else {
            return;
        };
        let asleep = self.sleeping || self.stream.is_asleep();
        if self.stream.stopped_by_user() || !asleep {
            // The last frame is stale now; repeating it would look like a live screen.
            self.stop_running();
            self.ended = Some(reason);
        }
    }

    fn may_run(&self) -> bool {
        self.viewers > 0 && self.ended.is_none() && !self.sleeping && !self.stream.is_asleep()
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

/// Poll `capture` until it yields a frame or `timeout` elapses.
///
/// Only [`ScreenError::NoFrameYet`] is retried; permission, sleep and unsupported errors fail
/// immediately. The timeout bounds how long an async capture (such as ScreenCaptureKit's
/// first frame) can delay a snapshot.
pub fn wait_for_first_frame<F>(mut capture: F, timeout: Duration) -> Result<Frame, ScreenError>
where
    F: FnMut(u64) -> Result<Frame, ScreenError>,
{
    let started = Instant::now();
    loop {
        match capture(super::now_us().max(1)) {
            Ok(frame) => return Ok(frame),
            Err(ScreenError::NoFrameYet) if started.elapsed() < timeout => {
                std::thread::sleep(Duration::from_millis(10));
            }
            Err(ScreenError::NoFrameYet) => {
                return Err(ScreenError::Capture(
                    "timed out waiting for the first frame".to_owned(),
                ));
            }
            Err(err) => return Err(err),
        }
    }
}
