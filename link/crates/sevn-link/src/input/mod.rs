//! Normalized DataChannel input validation and injection (plan 0075 D4).

use serde_json::json;

pub mod macos;
pub mod x11;

pub const PASTE_LIMIT: usize = 64 * 1024;

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum InputError {
    InvalidParams(String),
    PasteTooLarge,
    Unsupported(String),
}

impl std::fmt::Display for InputError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::InvalidParams(message) => write!(f, "invalid input: {message}"),
            Self::PasteTooLarge => f.write_str("paste_too_large"),
            Self::Unsupported(message) => write!(f, "unsupported: {message}"),
        }
    }
}

impl std::error::Error for InputError {}

/// Map normalized 0..1 coordinates onto screen pixels, clamping the far edge.
pub fn map_normalized(x: f64, y: f64, width: u32, height: u32) -> Result<(u32, u32), InputError> {
    if !x.is_finite() || !y.is_finite() || !(0.0..=1.0).contains(&x) || !(0.0..=1.0).contains(&y) {
        return Err(InputError::InvalidParams(
            "x and y must be normalized numbers between 0 and 1".to_owned(),
        ));
    }
    if width == 0 || height == 0 {
        return Err(InputError::InvalidParams(
            "screen dimensions must be positive".to_owned(),
        ));
    }
    let pixel_x = ((x * f64::from(width)).floor() as i64).clamp(0, i64::from(width - 1));
    let pixel_y = ((y * f64::from(height)).floor() as i64).clamp(0, i64::from(height - 1));
    Ok((pixel_x as u32, pixel_y as u32))
}

/// Text and paste events are capped at 64 KiB of UTF-8.
pub fn check_paste(text: &str) -> Result<(), InputError> {
    if text.len() > PASTE_LIMIT {
        return Err(InputError::PasteTooLarge);
    }
    Ok(())
}

pub fn selftest_map(args: &[String]) -> Result<(), String> {
    if args.len() < 4 {
        return Err("input-map needs x y width height".to_owned());
    }
    let parse = |name: &str, value: &String| -> Result<f64, String> {
        value
            .parse::<f64>()
            .map_err(|_| format!("{name} is not a number"))
    };
    let x = parse("x", &args[0])?;
    let y = parse("y", &args[1])?;
    let width = args[2]
        .parse::<u32>()
        .map_err(|_| "width is not an integer".to_owned())?;
    let height = args[3]
        .parse::<u32>()
        .map_err(|_| "height is not an integer".to_owned())?;
    let (px, py) = map_normalized(x, y, width, height).map_err(|err| err.to_string())?;
    println!("{}", json!({"x": px, "y": py}));
    Ok(())
}

pub fn selftest_paste(args: &[String]) -> Result<(), String> {
    let bytes = args
        .first()
        .ok_or_else(|| "input-paste needs a byte count".to_owned())?
        .parse::<usize>()
        .map_err(|_| "byte count is not an integer".to_owned())?;
    let text = "x".repeat(bytes);
    match check_paste(&text) {
        Ok(()) => {
            println!("{}", json!({"accepted": true}));
            Ok(())
        }
        Err(err) => {
            println!("{}", json!({"accepted": false, "error": "paste_too_large"}));
            let _ = err;
            Ok(())
        }
    }
}
