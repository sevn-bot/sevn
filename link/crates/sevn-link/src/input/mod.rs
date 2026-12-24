//! Normalized DataChannel input validation and injection (plan 0075 D4).

use serde_json::{Value, json};

use crate::screen::Frame;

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

#[derive(Debug, Clone, PartialEq)]
pub enum InputEvent {
    Move { x: f64, y: f64 },
    Down { x: f64, y: f64, button: u8 },
    Up { x: f64, y: f64, button: u8 },
    Wheel { x: f64, y: f64, dx: f64, dy: f64 },
    Key { key: String, mods: Vec<String> },
    Text { text: String },
    Paste { text: String },
}

fn required_number(value: &Value, name: &str) -> Result<f64, InputError> {
    value
        .get(name)
        .and_then(Value::as_f64)
        .filter(|number| number.is_finite())
        .ok_or_else(|| InputError::InvalidParams(format!("{name} must be a number")))
}

fn normalized(value: &Value, name: &str) -> Result<f64, InputError> {
    let number = required_number(value, name)?;
    if !(0.0..=1.0).contains(&number) {
        return Err(InputError::InvalidParams(format!(
            "{name} must be between 0 and 1"
        )));
    }
    Ok(number)
}

/// Parse and validate one DataChannel `stream:input` JSON event.
pub fn parse_event(value: &Value) -> Result<InputEvent, InputError> {
    let kind = value
        .get("t")
        .and_then(Value::as_str)
        .ok_or_else(|| InputError::InvalidParams("missing event type".to_owned()))?;
    match kind {
        "move" => Ok(InputEvent::Move {
            x: normalized(value, "x")?,
            y: normalized(value, "y")?,
        }),
        "down" | "up" => {
            let button = value.get("button").and_then(Value::as_u64).unwrap_or(0);
            if button > 2 {
                return Err(InputError::InvalidParams("button must be 0..2".to_owned()));
            }
            let x = normalized(value, "x")?;
            let y = normalized(value, "y")?;
            if kind == "down" {
                Ok(InputEvent::Down {
                    x,
                    y,
                    button: button as u8,
                })
            } else {
                Ok(InputEvent::Up {
                    x,
                    y,
                    button: button as u8,
                })
            }
        }
        "wheel" => Ok(InputEvent::Wheel {
            x: normalized(value, "x")?,
            y: normalized(value, "y")?,
            dx: value.get("dx").and_then(Value::as_f64).unwrap_or(0.0),
            dy: value.get("dy").and_then(Value::as_f64).unwrap_or(0.0),
        }),
        "key" => {
            let key = value
                .get("key")
                .and_then(Value::as_str)
                .filter(|key| !key.is_empty() && key.len() <= 64)
                .ok_or_else(|| InputError::InvalidParams("key must be 1..64 bytes".to_owned()))?;
            let mods = value
                .get("mods")
                .and_then(Value::as_array)
                .map(|items| {
                    items
                        .iter()
                        .filter_map(Value::as_str)
                        .map(str::to_owned)
                        .collect()
                })
                .unwrap_or_default();
            Ok(InputEvent::Key {
                key: key.to_owned(),
                mods,
            })
        }
        "text" | "paste" => {
            let text = value
                .get("text")
                .and_then(Value::as_str)
                .ok_or_else(|| InputError::InvalidParams("text must be a string".to_owned()))?;
            if text.is_empty() {
                return Err(InputError::InvalidParams(
                    "text must not be empty".to_owned(),
                ));
            }
            check_paste(text)?;
            if kind == "paste" {
                Ok(InputEvent::Paste {
                    text: text.to_owned(),
                })
            } else {
                Ok(InputEvent::Text {
                    text: text.to_owned(),
                })
            }
        }
        other => Err(InputError::InvalidParams(format!(
            "unknown input type {other}"
        ))),
    }
}

/// Inject one event into the host or desktop capture target.
pub fn inject(event: &InputEvent, frame: &Frame) -> Result<(), InputError> {
    #[cfg(target_os = "macos")]
    {
        macos::inject(event, frame.width, frame.height)
    }
    #[cfg(target_os = "linux")]
    {
        x11::inject(event, frame.width, frame.height)
    }
    #[cfg(not(any(target_os = "macos", target_os = "linux")))]
    {
        let _ = (event, frame);
        Err(InputError::Unsupported(
            "input injection is unavailable on this platform".to_owned(),
        ))
    }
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
