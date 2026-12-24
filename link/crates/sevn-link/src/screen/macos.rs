//! macOS screen capture (plan 0075 D3).
//!
//! Permission is checked without prompting (`CGPreflightScreenCaptureAccess`).
//! Live video uses a ScreenCaptureKit `SCStream` at up to 30 fps with a single
//! newest-frame slot; no stream starts without a viewer. The real capture path
//! stays behind the lifecycle engine in [`super::live`] and is covered by a
//! fake-stream unit test plus the operator `macos-tcc` live gate.

#[cfg(target_os = "macos")]
mod ffi {
    #[link(name = "CoreGraphics", kind = "framework")]
    unsafe extern "C" {
        fn CGPreflightScreenCaptureAccess() -> bool;
        fn CGMainDisplayID() -> u32;
        fn CGDisplayPixelsWide(display: u32) -> usize;
        fn CGDisplayPixelsHigh(display: u32) -> usize;
        fn CGDisplayIsAsleep(display: u32) -> bool;
    }

    #[link(name = "ApplicationServices", kind = "framework")]
    unsafe extern "C" {
        fn AXIsProcessTrusted() -> bool;
    }

    pub fn screen_recording_allowed() -> bool {
        unsafe { CGPreflightScreenCaptureAccess() }
    }

    pub fn accessibility_allowed() -> bool {
        unsafe { AXIsProcessTrusted() }
    }

    pub fn main_display_id() -> u32 {
        unsafe { CGMainDisplayID() }
    }

    pub fn main_display_size() -> (u32, u32) {
        let id = unsafe { CGMainDisplayID() };
        unsafe {
            (
                CGDisplayPixelsWide(id) as u32,
                CGDisplayPixelsHigh(id) as u32,
            )
        }
    }

    pub fn main_display_asleep() -> bool {
        let id = unsafe { CGMainDisplayID() };
        unsafe { CGDisplayIsAsleep(id) }
    }
}

#[cfg(target_os = "macos")]
pub fn screen_recording_allowed() -> bool {
    ffi::screen_recording_allowed()
}

#[cfg(target_os = "macos")]
pub fn accessibility_allowed() -> bool {
    ffi::accessibility_allowed()
}

#[cfg(not(target_os = "macos"))]
use crate::screen::{Frame, ScreenError};

#[cfg(not(target_os = "macos"))]
pub fn screen_recording_allowed() -> bool {
    false
}

#[cfg(not(target_os = "macos"))]
pub fn accessibility_allowed() -> bool {
    false
}

#[cfg(target_os = "macos")]
mod stream {
    use std::sync::{Arc, Mutex, OnceLock};

    use screencapturekit::cv::CVPixelBufferLockFlags;
    use screencapturekit::prelude::*;

    use super::ffi;
    use crate::screen::live::{CaptureStream, LiveCapture};
    use crate::screen::{Frame, ScreenError};

    struct SCStreamCapture {
        stream: Option<SCStream>,
        latest: Arc<Mutex<Option<Frame>>>,
        configured: Option<(u32, u32)>,
    }

    impl SCStreamCapture {
        fn new() -> Self {
            Self {
                stream: None,
                latest: Arc::new(Mutex::new(None)),
                configured: None,
            }
        }
    }

    impl CaptureStream for SCStreamCapture {
        fn start(&mut self) -> Result<(), ScreenError> {
            if self.stream.is_some() {
                return Ok(());
            }
            if !ffi::screen_recording_allowed() {
                return Err(ScreenError::NeedsPermission(
                    "Screen Recording permission is needed to view this Mac".to_owned(),
                ));
            }
            if ffi::main_display_asleep() {
                return Err(ScreenError::Capture("the display is asleep".to_owned()));
            }
            let content = SCShareableContent::get().map_err(|err| {
                ScreenError::Capture(format!("ScreenCaptureKit content unavailable: {err}"))
            })?;
            let main_id = ffi::main_display_id();
            let mut displays = content.displays();
            let display = displays
                .iter()
                .position(|item| item.display_id() == main_id)
                .map(|index| displays.swap_remove(index))
                .or_else(|| displays.into_iter().next())
                .ok_or_else(|| {
                    ScreenError::Capture("ScreenCaptureKit found no display".to_owned())
                })?;
            let source_width = display.width().max(2);
            let source_height = display.height().max(2);
            let target_width = source_width.clamp(1280, 1920) & !1;
            let target_height = (((u64::from(source_height) * u64::from(target_width))
                / u64::from(source_width))
            .max(2) as u32)
                & !1;
            let filter = SCContentFilter::create()
                .with_display(&display)
                .with_excluding_windows(&[])
                .build()
                .map_err(|err| ScreenError::Capture(format!("SCContentFilter failed: {err}")))?;
            let config = SCStreamConfiguration::new()
                .with_width(target_width)
                .with_height(target_height)
                .with_pixel_format(PixelFormat::BGRA)
                .with_shows_cursor(true)
                .with_fps(30)
                .with_queue_depth(1);
            let mut stream = SCStream::new(&filter, &config)
                .map_err(|err| ScreenError::Capture(format!("SCStream failed: {err}")))?;
            let latest = Arc::clone(&self.latest);
            stream
                .add_output_handler(
                    move |sample: CMSampleBuffer, kind: SCStreamOutputType| {
                        if kind != SCStreamOutputType::Screen {
                            return;
                        }
                        let Some(buffer) = sample.pixel_buffer() else {
                            return;
                        };
                        let Ok(guard) = buffer.lock(CVPixelBufferLockFlags::READ_ONLY) else {
                            return;
                        };
                        let width = guard.width();
                        let height = guard.height();
                        if width == 0 || height == 0 {
                            return;
                        }
                        // SAFETY: the pixel buffer is locked read-only for this guard's lifetime.
                        let Some(bytes) = (unsafe { guard.as_slice() }) else {
                            return;
                        };
                        let stride = guard.bytes_per_row();
                        if stride < width * 4 || bytes.len() < stride * height {
                            return;
                        }
                        let mut rgb = vec![0_u8; width * height * 3];
                        for row in 0..height {
                            let row_start = row * stride;
                            for col in 0..width {
                                let source = row_start + col * 4;
                                let target = (row * width + col) * 3;
                                // SCStreamConfiguration pins packed little-endian BGRA.
                                rgb[target] = bytes[source + 2];
                                rgb[target + 1] = bytes[source + 1];
                                rgb[target + 2] = bytes[source];
                            }
                        }
                        let frame =
                            Frame::new(width as u32, height as u32, crate::screen::now_us(), rgb);
                        if let Ok(mut slot) = latest.lock() {
                            // Newest wins when the encoder is behind.
                            *slot = Some(frame);
                        }
                    },
                    SCStreamOutputType::Screen,
                )
                .map_err(|err| {
                    ScreenError::Capture(format!("SCStream output registration failed: {err}"))
                })?;
            stream.start_capture().map_err(|err| {
                ScreenError::Capture(format!("ScreenCaptureKit start failed: {err}"))
            })?;
            self.configured = Some((source_width, source_height));
            self.stream = Some(stream);
            Ok(())
        }

        fn stop(&mut self) {
            if let Some(stream) = self.stream.take() {
                let _ = stream.stop_capture();
            }
            self.configured = None;
            if let Ok(mut slot) = self.latest.lock() {
                *slot = None;
            }
        }

        fn take_latest(&mut self) -> Option<Frame> {
            self.latest.lock().ok().and_then(|mut slot| slot.take())
        }

        fn display_changed(&mut self) -> bool {
            let Some(configured) = self.configured else {
                return false;
            };
            ffi::main_display_size() != configured
        }

        fn is_asleep(&self) -> bool {
            ffi::main_display_asleep()
        }
    }

    impl Drop for SCStreamCapture {
        fn drop(&mut self) {
            self.stop();
        }
    }

    static LIVE: OnceLock<Mutex<Option<LiveCapture<SCStreamCapture>>>> = OnceLock::new();

    fn with_live<T>(body: impl FnOnce(&mut LiveCapture<SCStreamCapture>) -> T) -> T {
        let cell = LIVE.get_or_init(|| Mutex::new(None));
        let mut guard = cell.lock().unwrap_or_else(|poisoned| poisoned.into_inner());
        if guard.is_none() {
            *guard = Some(LiveCapture::new(SCStreamCapture::new()));
        }
        let live = guard.as_mut().expect("live capture initialized");
        body(live)
    }

    pub fn viewer_attached() -> Result<(), ScreenError> {
        with_live(|live| live.viewer_attached())
    }

    pub fn viewer_detached() {
        with_live(|live| live.viewer_detached());
    }

    pub fn capture_display(timestamp_us: u64) -> Result<Frame, ScreenError> {
        with_live(|live| live.capture(timestamp_us))
    }

    pub fn display_changed() -> Result<(), ScreenError> {
        with_live(|live| live.display_changed())
    }

    pub fn sleep_display() {
        with_live(|live| live.sleep());
    }

    pub fn wake_display() -> Result<(), ScreenError> {
        with_live(|live| live.wake())
    }

    pub fn stop_display() {
        with_live(|live| live.stop());
    }
}

#[cfg(target_os = "macos")]
pub use stream::{
    capture_display, display_changed, sleep_display, stop_display, viewer_attached,
    viewer_detached, wake_display,
};

#[cfg(not(target_os = "macos"))]
pub fn viewer_attached() -> Result<(), ScreenError> {
    Ok(())
}

#[cfg(not(target_os = "macos"))]
pub fn viewer_detached() {}

#[cfg(not(target_os = "macos"))]
pub fn display_changed() -> Result<(), ScreenError> {
    Ok(())
}

#[cfg(not(target_os = "macos"))]
pub fn sleep_display() {}

#[cfg(not(target_os = "macos"))]
pub fn wake_display() -> Result<(), ScreenError> {
    Ok(())
}

#[cfg(not(target_os = "macos"))]
pub fn stop_display() {}

#[cfg(not(target_os = "macos"))]
pub fn capture_display(_timestamp_us: u64) -> Result<Frame, ScreenError> {
    Err(ScreenError::Unsupported(
        "host screen capture is only available on macOS".to_owned(),
    ))
}
