//! Linux X11/XTest input injection conventions (plan 0075 D4).

#![allow(dead_code)]

use super::{InputError, InputEvent, map_normalized};

pub fn inject(event: &InputEvent, width: u32, height: u32) -> Result<(), InputError> {
    if !cfg!(target_os = "linux") {
        return Err(InputError::Unsupported(
            "X11 input injection requires Linux".to_owned(),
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
