//! macOS screen capture (plan 0075 D3).
//!
//! Permission is checked without prompting (`CGPreflightScreenCaptureAccess`).
//! Live video uses a ScreenCaptureKit `SCStream` at up to 30 fps with a single
//! newest-frame slot; no stream starts without a viewer. ScreenCaptureKit is
//! bound directly through `objc2-screen-capture-kit` (no Metal or Swift bridge),
//! so builds with Xcode 16.4 / macOS 15 SDK. The real capture path stays behind
//! the lifecycle engine in [`super::live`] and is covered by fake-stream unit
//! tests plus the operator `macos-tcc` live gate.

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
    use std::sync::mpsc;
    use std::sync::{Arc, Mutex, OnceLock};
    use std::time::Duration;

    use block2::RcBlock;
    use dispatch2::{DispatchQueue, DispatchQueueAttr, DispatchRetained};
    use objc2::rc::Retained;
    use objc2::runtime::ProtocolObject;
    use objc2::{AllocAnyThread, DefinedClass, define_class, msg_send};
    use objc2_core_media::{CMSampleBuffer, CMTime};
    use objc2_core_video::{
        CVPixelBuffer, CVPixelBufferGetBaseAddress, CVPixelBufferGetBytesPerRow,
        CVPixelBufferGetHeight, CVPixelBufferGetWidth, CVPixelBufferLockBaseAddress,
        CVPixelBufferLockFlags, CVPixelBufferUnlockBaseAddress, kCVPixelFormatType_32BGRA,
    };
    use objc2_foundation::{NSArray, NSError, NSObject, NSObjectProtocol};
    use objc2_screen_capture_kit::{
        SCContentFilter, SCShareableContent, SCStream, SCStreamConfiguration, SCStreamDelegate,
        SCStreamErrorCode, SCStreamOutput, SCStreamOutputType,
    };

    use super::ffi;
    use crate::screen::live::{CaptureStream, LiveCapture};
    use crate::screen::{Frame, ScreenError};

    const CONTENT_TIMEOUT: Duration = Duration::from_secs(5);
    const CAPTURE_TIMEOUT: Duration = Duration::from_secs(5);
    const STOP_TIMEOUT: Duration = Duration::from_secs(1);

    struct StreamEnd {
        reason: String,
        by_user: bool,
    }

    struct OutputIvars {
        latest: Arc<Mutex<Option<Frame>>>,
        stopped: Arc<Mutex<Option<StreamEnd>>>,
    }

    define_class!(
        #[unsafe(super(NSObject))]
        #[ivars = OutputIvars]
        struct CaptureOutput;

        unsafe impl NSObjectProtocol for CaptureOutput {}

        unsafe impl SCStreamDelegate for CaptureOutput {
            #[unsafe(method(stream:didStopWithError:))]
            fn stream_did_stop_with_error(&self, _stream: &SCStream, error: &NSError) {
                if let Ok(mut slot) = self.ivars().stopped.lock() {
                    *slot = Some(StreamEnd {
                        reason: format!("screen capture stopped: {}", error.localizedDescription()),
                        by_user: error.code() == SCStreamErrorCode::UserStopped.0,
                    });
                }
            }
        }

        unsafe impl SCStreamOutput for CaptureOutput {
            #[unsafe(method(stream:didOutputSampleBuffer:ofType:))]
            fn stream_did_output_sample_buffer_of_type(
                &self,
                _stream: &SCStream,
                sample_buffer: &CMSampleBuffer,
                kind: SCStreamOutputType,
            ) {
                if kind != SCStreamOutputType::Screen {
                    return;
                }
                let Some(buffer) = (unsafe { sample_buffer.image_buffer() }) else {
                    return;
                };
                let buffer: &CVPixelBuffer = &buffer;
                if unsafe { CVPixelBufferLockBaseAddress(buffer, CVPixelBufferLockFlags::ReadOnly) }
                    != 0
                {
                    return;
                }
                let width = CVPixelBufferGetWidth(buffer);
                let height = CVPixelBufferGetHeight(buffer);
                let stride = CVPixelBufferGetBytesPerRow(buffer);
                let base = CVPixelBufferGetBaseAddress(buffer).cast::<u8>();
                let frame = if width > 0 && height > 0 && stride >= width * 4 && !base.is_null() {
                    // SAFETY: the pixel buffer is locked read-only for the lifetime of `base`.
                    let bytes = unsafe { std::slice::from_raw_parts(base, stride * height) };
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
                    Some(Frame::new(
                        width as u32,
                        height as u32,
                        crate::screen::now_us(),
                        rgb,
                    ))
                } else {
                    None
                };
                // SAFETY: the buffer was locked successfully above.
                unsafe {
                    CVPixelBufferUnlockBaseAddress(buffer, CVPixelBufferLockFlags::ReadOnly);
                }
                if let Some(frame) = frame
                    && let Ok(mut slot) = self.ivars().latest.lock()
                {
                    // Newest wins when the encoder is behind.
                    *slot = Some(frame);
                }
            }
        }
    );

    impl CaptureOutput {
        fn new(
            latest: Arc<Mutex<Option<Frame>>>,
            stopped: Arc<Mutex<Option<StreamEnd>>>,
        ) -> Retained<Self> {
            let this = Self::alloc().set_ivars(OutputIvars { latest, stopped });
            unsafe { msg_send![super(this), init] }
        }
    }

    struct StreamState {
        stream: Retained<SCStream>,
        _output: Retained<CaptureOutput>,
        _queue: DispatchRetained<DispatchQueue>,
    }

    // Objective-C object access is serialized through the global LIVE mutex; the object's
    // callbacks only touch the mutex-guarded latest and stopped slots.
    unsafe impl Send for StreamState {}

    struct SCStreamCapture {
        state: Option<StreamState>,
        latest: Arc<Mutex<Option<Frame>>>,
        /// One slot per started stream, so a late callback never marks its successor.
        stopped: Arc<Mutex<Option<StreamEnd>>>,
        configured: Option<(u32, u32)>,
    }

    fn wait_for_error(
        timeout: Duration,
        operation: impl FnOnce(&RcBlock<dyn Fn(*mut NSError)>),
    ) -> Result<(), String> {
        let (tx, rx) = mpsc::channel::<Option<String>>();
        let block = RcBlock::new(move |error: *mut NSError| {
            let message = if error.is_null() {
                None
            } else {
                Some(unsafe { (*error).localizedDescription().to_string() })
            };
            let _ = tx.send(message);
        });
        operation(&block);
        match rx.recv_timeout(timeout) {
            Ok(None) => Ok(()),
            Ok(Some(message)) => Err(message),
            Err(_) => Err("completion timed out".to_owned()),
        }
    }

    fn shareable_content() -> Result<Retained<SCShareableContent>, ScreenError> {
        let (tx, rx) = mpsc::channel::<Result<usize, String>>();
        let block = RcBlock::new(
            move |content: *mut SCShareableContent, error: *mut NSError| {
                let result = if !error.is_null() {
                    Err(unsafe { (*error).localizedDescription().to_string() })
                } else if content.is_null() {
                    Err("ScreenCaptureKit returned no content".to_owned())
                } else {
                    // Retain the transient content object so it can cross the channel.
                    Ok(unsafe { Retained::retain(content) }
                        .map(|retained| Retained::into_raw(retained) as usize)
                        .unwrap_or(0))
                };
                if let Err(mpsc::SendError(Ok(ptr))) = tx.send(result)
                    && ptr != 0
                {
                    // SAFETY: `ptr` is an owned reference from `Retained::into_raw`.
                    unsafe {
                        drop(Retained::<SCShareableContent>::from_raw(
                            ptr as *mut SCShareableContent,
                        ));
                    }
                }
            },
        );
        unsafe {
            SCShareableContent::getShareableContentWithCompletionHandler(&block);
        }
        let received = rx.recv_timeout(CONTENT_TIMEOUT).map_err(|_| {
            ScreenError::Capture("ScreenCaptureKit content request timed out".to_owned())
        })?;
        match received {
            Ok(ptr) if ptr != 0 => {
                // SAFETY: `ptr` is an owned reference from `Retained::into_raw`.
                unsafe { Retained::from_raw(ptr as *mut SCShareableContent) }.ok_or_else(|| {
                    ScreenError::Capture("ScreenCaptureKit returned no content".to_owned())
                })
            }
            Ok(_) => Err(ScreenError::Capture(
                "ScreenCaptureKit returned no content".to_owned(),
            )),
            Err(message) => Err(ScreenError::Capture(format!(
                "ScreenCaptureKit content unavailable: {message}"
            ))),
        }
    }

    impl SCStreamCapture {
        fn new() -> Self {
            Self {
                state: None,
                latest: Arc::new(Mutex::new(None)),
                stopped: Arc::new(Mutex::new(None)),
                configured: None,
            }
        }
    }

    impl CaptureStream for SCStreamCapture {
        fn start(&mut self) -> Result<(), ScreenError> {
            if self.state.is_some() {
                return Ok(());
            }
            if !ffi::screen_recording_allowed() {
                return Err(ScreenError::NeedsPermission(
                    "Screen Recording permission is needed to view this Mac".to_owned(),
                ));
            }
            if ffi::main_display_asleep() {
                return Err(ScreenError::Asleep);
            }
            let content = shareable_content()?;
            let main_id = ffi::main_display_id();
            let displays = unsafe { content.displays() };
            let display = displays
                .iter()
                .find(|item| unsafe { item.displayID() } == main_id)
                .or_else(|| displays.iter().next())
                .ok_or_else(|| {
                    ScreenError::Capture("ScreenCaptureKit found no display".to_owned())
                })?;
            let source_width = unsafe { display.width() }.max(2) as u32;
            let source_height = unsafe { display.height() }.max(2) as u32;
            let target_width = source_width.clamp(1280, 1920) & !1;
            let target_height = (((u64::from(source_height) * u64::from(target_width))
                / u64::from(source_width))
            .max(2) as u32)
                & !1;
            let filter = unsafe {
                SCContentFilter::initWithDisplay_excludingWindows(
                    SCContentFilter::alloc(),
                    &display,
                    &NSArray::new(),
                )
            };
            let config = unsafe { SCStreamConfiguration::new() };
            unsafe {
                config.setWidth(target_width as usize);
                config.setHeight(target_height as usize);
                config.setPixelFormat(kCVPixelFormatType_32BGRA);
                config.setShowsCursor(true);
                config.setMinimumFrameInterval(CMTime::new(1, 30));
                config.setQueueDepth(1);
            }
            self.stopped = Arc::new(Mutex::new(None));
            let output = CaptureOutput::new(Arc::clone(&self.latest), Arc::clone(&self.stopped));
            let delegate: &ProtocolObject<dyn SCStreamDelegate> =
                ProtocolObject::from_ref(&*output);
            let stream = unsafe {
                SCStream::initWithFilter_configuration_delegate(
                    SCStream::alloc(),
                    &filter,
                    &config,
                    Some(delegate),
                )
            };
            let queue = DispatchQueue::new("sevn.screen.capture", DispatchQueueAttr::SERIAL);
            let proto: &ProtocolObject<dyn SCStreamOutput> = ProtocolObject::from_ref(&*output);
            unsafe {
                stream
                    .addStreamOutput_type_sampleHandlerQueue_error(
                        proto,
                        SCStreamOutputType::Screen,
                        Some(&queue),
                    )
                    .map_err(|err| {
                        ScreenError::Capture(format!(
                            "SCStream output registration failed: {}",
                            err.localizedDescription()
                        ))
                    })?;
            }
            wait_for_error(CAPTURE_TIMEOUT, |block| unsafe {
                stream.startCaptureWithCompletionHandler(Some(block));
            })
            .map_err(|message| {
                ScreenError::Capture(format!("ScreenCaptureKit start failed: {message}"))
            })?;
            self.configured = Some(ffi::main_display_size());
            self.state = Some(StreamState {
                stream,
                _output: output,
                _queue: queue,
            });
            Ok(())
        }

        fn stop(&mut self) {
            if let Some(state) = self.state.take() {
                let _ = wait_for_error(STOP_TIMEOUT, |block| unsafe {
                    state.stream.stopCaptureWithCompletionHandler(Some(block));
                });
            }
            self.configured = None;
            self.stopped = Arc::new(Mutex::new(None));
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

        fn stop_reason(&self) -> Option<String> {
            let slot = self.stopped.lock().ok()?;
            slot.as_ref().map(|end| end.reason.clone())
        }

        fn stopped_by_user(&self) -> bool {
            self.stopped
                .lock()
                .is_ok_and(|slot| slot.as_ref().is_some_and(|end| end.by_user))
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

    pub fn viewer_count() -> usize {
        with_live(|live| live.viewer_count())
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
    capture_display, display_changed, sleep_display, stop_display, viewer_attached, viewer_count,
    viewer_detached, wake_display,
};

#[cfg(not(target_os = "macos"))]
pub fn viewer_attached() -> Result<(), ScreenError> {
    Ok(())
}

#[cfg(not(target_os = "macos"))]
pub fn viewer_detached() {}

#[cfg(not(target_os = "macos"))]
pub fn viewer_count() -> usize {
    0
}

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
