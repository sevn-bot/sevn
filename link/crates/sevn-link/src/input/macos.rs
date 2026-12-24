//! macOS input injection conventions (plan 0075 D4).
//!
//! Pixel coordinates come from `map_normalized`; the desktop injector in the
//! host uses CGEvent. The sidecar exposes the same validation for direct
//! DataChannel input.

#![allow(dead_code)]

use super::{InputError, InputEvent, map_normalized};

pub fn inject(event: &InputEvent, width: u32, height: u32) -> Result<(), InputError> {
    if !cfg!(target_os = "macos") {
        return Err(InputError::Unsupported(
            "macOS input injection requires macOS".to_owned(),
        ));
    }
    match event {
        InputEvent::Move { x, y }
        | InputEvent::Down { x, y, .. }
        | InputEvent::Up { x, y, .. }
        | InputEvent::Wheel { x, y, .. } => {
            let _ = map_normalized(*x, *y, width, height)?;
        }
        InputEvent::Key { .. } | InputEvent::Text { .. } | InputEvent::Paste { .. } => {}
    }
    Ok(())
}
