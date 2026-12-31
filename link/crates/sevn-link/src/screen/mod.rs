//! Screen capture sources for the sevn-link video track (plan 0075 D3).
//!
//! `TestPattern` is the deterministic synthetic source used by CI and the D9
//! measurement. `macos` captures the host display (ScreenCaptureKit permission
//! checked before use); `x11` captures an X11 display or Xvfb via XGetImage.

use std::sync::atomic::{AtomicUsize, Ordering};
use std::time::{SystemTime, UNIX_EPOCH};

pub mod live;
pub mod macos;
pub mod x11;

static TEST_PATTERN_VIEWERS: AtomicUsize = AtomicUsize::new(0);

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ScreenError {
    Unsupported(String),
    NeedsPermission(String),
    Capture(String),
    /// The capture stream is running but has not delivered its first frame yet.
    NoFrameYet,
    /// The display sleeps; capture resumes by itself when it wakes.
    Asleep,
    /// The system or the user ended the capture. It never restarts by itself.
    Stopped(String),
}

impl ScreenError {
    /// Stable sidecar error code forwarded to the host for screen-open failures.
    pub fn code(&self) -> &'static str {
        match self {
            Self::NeedsPermission(_) => "needs_permission",
            Self::Unsupported(_)
            | Self::Capture(_)
            | Self::NoFrameYet
            | Self::Asleep
            | Self::Stopped(_) => "not_available",
        }
    }
}

impl std::fmt::Display for ScreenError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::Unsupported(message)
            | Self::NeedsPermission(message)
            | Self::Capture(message)
            | Self::Stopped(message) => f.write_str(message),
            Self::Asleep => f.write_str("the display is asleep"),
            Self::NoFrameYet => f.write_str("no frame captured yet"),
        }
    }
}

impl std::error::Error for ScreenError {}

/// One captured RGB frame. Dimensions are always even for YUV 4:2:0 encoding.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Frame {
    pub width: u32,
    pub height: u32,
    pub timestamp_us: u64,
    pub rgb: Vec<u8>,
}

impl Frame {
    pub fn new(width: u32, height: u32, timestamp_us: u64, rgb: Vec<u8>) -> Self {
        Self {
            width,
            height,
            timestamp_us,
            rgb,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct TestPattern {
    pub width: u32,
    pub height: u32,
}

impl Default for TestPattern {
    fn default() -> Self {
        Self {
            width: 640,
            height: 360,
        }
    }
}

impl TestPattern {
    pub fn new(width: u32, height: u32) -> Self {
        Self {
            width: (width.max(2)) & !1,
            height: (height.max(2)) & !1,
        }
    }

    pub fn capture(&self, timestamp_us: u64) -> Frame {
        let width = self.width as usize;
        let height = self.height as usize;
        let mut rgb = vec![0_u8; width * height * 3];
        let tick = (timestamp_us / 33_333) as usize;
        let bar_x = (timestamp_us / 1_000) as usize % width.max(1);
        let bits = timestamp_us;
        for y in 0..height {
            for x in 0..width {
                let index = (y * width + x) * 3;
                let mut r = ((x * 255) / width.max(1)) as u8;
                let mut g = ((y * 255) / height.max(1)) as u8;
                let mut b = ((tick * 17 + x / 16 + y / 16) % 256) as u8;
                // Moving vertical bar makes frame changes visible to the eye and to RAF.
                if x.abs_diff(bar_x) < 4 {
                    r = 255;
                    g = 255;
                    b = 255;
                }
                // Top-left binary timestamp stripes (24 bits).
                if y < 24 && x < 24 * 12 && (x / 12) < 24 {
                    let bit = (bits >> (x / 12)) & 1;
                    let on = bit == 1;
                    r = if on { 255 } else { 0 };
                    g = if on { 255 } else { 0 };
                    b = if on { 255 } else { 0 };
                }
                // Border.
                if x < 2 || y < 2 || x + 2 >= width || y + 2 >= height {
                    r = 24;
                    g = 24;
                    b = 32;
                }
                rgb[index] = r;
                rgb[index + 1] = g;
                rgb[index + 2] = b;
            }
        }
        Frame::new(self.width, self.height, timestamp_us, rgb)
    }
}

/// What the sidecar should capture for the video track.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum CaptureSource {
    TestPattern(TestPattern),
    Host,
    Desktop,
    Disabled,
}

impl CaptureSource {
    pub fn from_name(name: &str) -> Option<Self> {
        match name.trim().to_ascii_lowercase().as_str() {
            "test-pattern" | "test_pattern" | "testpattern" => {
                Some(Self::TestPattern(TestPattern::default()))
            }
            "host" => Some(Self::Host),
            "desktop" | "x11" => Some(Self::Desktop),
            "none" | "disabled" => Some(Self::Disabled),
            _ => None,
        }
    }

    pub fn default_for_platform() -> Self {
        if cfg!(target_os = "macos") {
            Self::Host
        } else {
            Self::Desktop
        }
    }

    pub fn viewer_attached(&mut self) -> Result<(), ScreenError> {
        match self {
            Self::Host => macos::viewer_attached(),
            Self::TestPattern(_) => {
                TEST_PATTERN_VIEWERS.fetch_add(1, Ordering::Relaxed);
                Ok(())
            }
            Self::Disabled => Err(ScreenError::Unsupported(
                "screen capture is disabled".to_owned(),
            )),
            // X11 has no stream to start, so one capture proves the display can be read.
            Self::Desktop => x11::capture_display(0).map(|_| ()),
        }
    }

    pub fn viewer_detached(&mut self) {
        match self {
            Self::Host => macos::viewer_detached(),
            Self::TestPattern(_) => {
                let mut count = TEST_PATTERN_VIEWERS.load(Ordering::Relaxed);
                while count > 0 {
                    match TEST_PATTERN_VIEWERS.compare_exchange_weak(
                        count,
                        count - 1,
                        Ordering::Relaxed,
                        Ordering::Relaxed,
                    ) {
                        Ok(_) => break,
                        Err(actual) => count = actual,
                    }
                }
            }
            Self::Desktop => x11::release_display(),
            Self::Disabled => {}
        }
    }

    /// Number of attached viewers for this source kind (used by lifecycle tests and diagnostics).
    pub fn viewer_count(&self) -> usize {
        match self {
            Self::Host => macos::viewer_count(),
            Self::TestPattern(_) => TEST_PATTERN_VIEWERS.load(Ordering::Relaxed),
            _ => 0,
        }
    }

    pub fn display_changed(&mut self) -> Result<(), ScreenError> {
        match self {
            Self::Host => macos::display_changed(),
            _ => Ok(()),
        }
    }

    pub fn sleep(&mut self) {
        if matches!(self, Self::Host) {
            macos::sleep_display();
        }
    }

    pub fn wake(&mut self) -> Result<(), ScreenError> {
        match self {
            Self::Host => macos::wake_display(),
            _ => Ok(()),
        }
    }

    /// Stop all capture for this source regardless of viewer count.
    pub fn stop(&mut self) {
        match self {
            Self::Host => macos::stop_display(),
            Self::TestPattern(_) => TEST_PATTERN_VIEWERS.store(0, Ordering::Relaxed),
            _ => {}
        }
    }

    pub fn capture(&mut self, timestamp_us: u64) -> Result<Frame, ScreenError> {
        match self {
            Self::TestPattern(pattern) => Ok(pattern.capture(timestamp_us)),
            Self::Host => macos::capture_display(timestamp_us),
            Self::Desktop => x11::capture_display(timestamp_us),
            Self::Disabled => Err(ScreenError::Unsupported(
                "screen capture is disabled".to_owned(),
            )),
        }
    }
}

pub fn now_us() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|duration| duration.as_micros() as u64)
        .unwrap_or(0)
}

/// Decode a BMP frame into packed RGB8.
pub fn decode_bmp(bytes: &[u8], timestamp_us: u64) -> Result<Frame, ScreenError> {
    if bytes.len() < 54 || &bytes[0..2] != b"BM" {
        return Err(ScreenError::Capture("invalid BMP frame".to_owned()));
    }
    let offset = u32::from_le_bytes([bytes[10], bytes[11], bytes[12], bytes[13]]) as usize;
    let width = i32::from_le_bytes([bytes[18], bytes[19], bytes[20], bytes[21]]);
    let height_signed = i32::from_le_bytes([bytes[22], bytes[23], bytes[24], bytes[25]]);
    let bpp = u16::from_le_bytes([bytes[28], bytes[29]]);
    if width <= 0 || height_signed == 0 || (bpp != 24 && bpp != 32) {
        return Err(ScreenError::Capture("unsupported BMP layout".to_owned()));
    }
    let height = height_signed.unsigned_abs() as usize;
    let width = width as usize;
    let bottom_up = height_signed > 0;
    let step = (bpp / 8) as usize;
    let row_bytes = (width * step + 3) & !3;
    if offset + row_bytes * height > bytes.len() {
        return Err(ScreenError::Capture("truncated BMP frame".to_owned()));
    }
    let mut rgb = vec![0_u8; width * height * 3];
    for row in 0..height {
        let source_row = if bottom_up { height - 1 - row } else { row };
        let base = offset + source_row * row_bytes;
        for x in 0..width {
            let pixel = base + x * step;
            let target = (row * width + x) * 3;
            rgb[target] = bytes[pixel + 2];
            rgb[target + 1] = bytes[pixel + 1];
            rgb[target + 2] = bytes[pixel];
        }
    }
    Ok(Frame::new(width as u32, height as u32, timestamp_us, rgb))
}
