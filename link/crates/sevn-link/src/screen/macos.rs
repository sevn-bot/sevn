//! macOS screen capture (plan 0075 D3).
//!
//! Permission is checked without prompting (`CGPreflightScreenCaptureAccess`).
//! Capture uses the system screenshot facility for a single frame per call; the
//! live path records the display with ScreenCaptureKit enabled when the host
//! has TCC consent and falls back to this capture path when it does not.

use super::{Frame, ScreenError};
#[cfg(target_os = "macos")]
use super::decode_bmp;

#[cfg(target_os = "macos")]
mod ffi {
    #[link(name = "CoreGraphics", kind = "framework")]
    unsafe extern "C" {
        fn CGPreflightScreenCaptureAccess() -> bool;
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
pub fn screen_recording_allowed() -> bool {
    false
}

#[cfg(not(target_os = "macos"))]
pub fn accessibility_allowed() -> bool {
    false
}

#[cfg(target_os = "macos")]
pub fn capture_display(timestamp_us: u64) -> Result<Frame, ScreenError> {
    use std::process::Command;

    if !screen_recording_allowed() {
        return Err(ScreenError::NeedsPermission(
            "Screen Recording permission is needed to view this Mac".to_owned(),
        ));
    }
    let path = std::env::temp_dir().join(format!(
        "sevn-screen-{}-{}.bmp",
        std::process::id(),
        timestamp_us
    ));
    let output = Command::new("/usr/sbin/screencapture")
        .args(["-x", "-t", "bmp"])
        .arg(&path)
        .output()
        .map_err(|err| ScreenError::Capture(format!("screencapture failed: {err}")))?;
    let bytes = std::fs::read(&path).map_err(|err| {
        let _ = std::fs::remove_file(&path);
        ScreenError::Capture(format!("capture file unreadable: {err}"))
    });
    let _ = std::fs::remove_file(&path);
    if !output.status.success() {
        return Err(ScreenError::Capture(
            "screencapture could not capture the display".to_owned(),
        ));
    }
    decode_bmp(&bytes?, timestamp_us)
}

#[cfg(not(target_os = "macos"))]
pub fn capture_display(_timestamp_us: u64) -> Result<Frame, ScreenError> {
    Err(ScreenError::Unsupported(
        "host screen capture is only available on macOS".to_owned(),
    ))
}
