//! Linux X11/Xvfb input conventions (plan 0075 D4).
//!
//! The host applies validated events with XTest through its `screen.input`
//! handler; the sidecar module keeps the platform's coordinate contract
//! (`map_normalized`, clamped 0..=width-1) for DataChannel input parsing.

use super::map_normalized;

pub fn point(x: f64, y: f64, width: u32, height: u32) -> Result<(u32, u32), super::InputError> {
    map_normalized(x, y, width, height)
}
