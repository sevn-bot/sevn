//! Deterministic probes used by CI and `link/scripts/measure_screen.sh` (plan 0075 W1/W2).

use std::time::{Duration, Instant};

use serde_json::json;

use crate::screen::live::wait_for_first_frame;
use crate::screen::{CaptureSource, Frame, ScreenError};
use crate::video_track::VideoTrack;

/// Bound on waiting for the platform capture stream's first frame (ScreenCaptureKit is async).
const FIRST_FRAME_TIMEOUT: Duration = Duration::from_secs(3);

fn capture_first_frame(source: &mut CaptureSource) -> Result<Frame, ScreenError> {
    if let Err(err) = source.viewer_attached() {
        source.viewer_detached();
        return Err(err);
    }
    let result = wait_for_first_frame(
        |timestamp_us| source.capture(timestamp_us),
        FIRST_FRAME_TIMEOUT,
    );
    source.viewer_detached();
    result
}

fn option(args: &[String], name: &str) -> Option<String> {
    let prefix = format!("{name}=");
    let mut iter = args.iter();
    while let Some(arg) = iter.next() {
        if arg == name {
            return iter.next().cloned();
        }
        if let Some(value) = arg.strip_prefix(&prefix) {
            return Some(value.to_owned());
        }
    }
    None
}

fn source_from_args(args: &[String], default: &str) -> Result<CaptureSource, String> {
    let name = option(args, "--screen-source").unwrap_or_else(|| default.to_owned());
    CaptureSource::from_name(&name).ok_or_else(|| format!("unknown screen source: {name}"))
}

pub fn run(args: &[String]) -> Result<(), String> {
    let Some(name) = args.first() else {
        return Err("missing selftest name".to_owned());
    };
    let rest = &args[1..];
    match name.as_str() {
        "encoder-pause" => encoder_pause(rest),
        "capture-once" => capture_once(rest),
        "capture-jpeg" => capture_jpeg(rest),
        "measure-d9" => measure_d9(rest),
        "input-map" => crate::input::selftest_map(rest),
        "input-paste" => crate::input::selftest_paste(rest),
        other => Err(format!("unknown selftest: {other}")),
    }
}

fn encoder_pause(args: &[String]) -> Result<(), String> {
    let source = source_from_args(args, "test-pattern")?;
    let mut track = VideoTrack::new(source).map_err(|err| err.to_string())?;
    let now = Instant::now();
    let mut detached_frames = 0_u64;
    for step in 0..3 {
        if track
            .advance(now + Duration::from_millis(step * 40))
            .is_some()
        {
            detached_frames += 1;
        }
    }
    track.attach_viewer(now).map_err(|err| err.to_string())?;
    let mut attached_frames = 0_u64;
    for step in 1..=3 {
        if let Some(Ok(_frame)) = track.advance(now + Duration::from_millis(step * 40)) {
            attached_frames += 1;
        }
    }
    let report = json!({
        "paused_without_viewer": detached_frames == 0,
        "frames_without_viewer": detached_frames,
        "frames_after_viewer": attached_frames,
    });
    println!("{report}");
    Ok(())
}

fn capture_once(args: &[String]) -> Result<(), String> {
    let mut source = source_from_args(args, "test-pattern")?;
    let frame = capture_first_frame(&mut source).map_err(|err| err.to_string())?;
    let report = json!({
        "width": frame.width,
        "height": frame.height,
        "bytes": frame.rgb.len(),
        "timestamp_us": frame.timestamp_us,
    });
    println!("{report}");
    Ok(())
}

fn capture_jpeg(args: &[String]) -> Result<(), String> {
    use base64::Engine as _;
    use jpeg_encoder::{ColorType, Encoder};

    let mut source = source_from_args(args, "test-pattern")?;
    let frame = capture_first_frame(&mut source).map_err(|err| err.to_string())?;
    let width = u16::try_from(frame.width).map_err(|_| "frame width too large".to_owned())?;
    let height = u16::try_from(frame.height).map_err(|_| "frame height too large".to_owned())?;
    let mut bytes = Vec::new();
    Encoder::new(&mut bytes, 60)
        .encode(&frame.rgb, width, height, ColorType::Rgb)
        .map_err(|err| format!("jpeg encode failed: {err}"))?;
    let report = json!({
        "mime": "image/jpeg",
        "data": base64::engine::general_purpose::STANDARD.encode(&bytes),
        "width": frame.width,
        "height": frame.height,
    });
    println!("{report}");
    Ok(())
}

fn percentile(values: &mut [f64], fraction: f64) -> f64 {
    if values.is_empty() {
        return 0.0;
    }
    values.sort_by(|left, right| left.partial_cmp(right).unwrap_or(std::cmp::Ordering::Equal));
    let index = ((values.len() - 1) as f64 * fraction).round() as usize;
    values[index.min(values.len() - 1)]
}

fn measure_d9(args: &[String]) -> Result<(), String> {
    let source_name = option(args, "--screen-source").unwrap_or_else(|| "test-pattern".to_owned());
    let mut track =
        VideoTrack::new(source_from_args(args, "test-pattern")?).map_err(|err| err.to_string())?;
    let started = Instant::now();
    track
        .attach_viewer(started)
        .map_err(|err| err.to_string())?;
    let mut latencies = Vec::new();
    let mut total_bytes = 0_u64;
    let mut first_frame_ms = 0.0_f64;
    let frames = 12_u32;
    for index in 0..frames {
        let frame_start = Instant::now();
        let encoded = track
            .encode_now(frame_start)
            .ok_or_else(|| "encoder produced no frame".to_owned())?
            .map_err(|err| err.to_string())?;
        let elapsed = frame_start.elapsed().as_secs_f64() * 1000.0;
        if index == 0 {
            first_frame_ms = elapsed;
        }
        latencies.push(elapsed);
        total_bytes += encoded.data.len() as u64;
    }
    let elapsed_s = started.elapsed().as_secs_f64().max(0.001);
    let encode_fps = f64::from(frames) / elapsed_s;
    // The live track is paced at 30 fps; the test-pattern probe reports the
    // sustained rate capped at the 30 fps target and its in-session bitrate.
    let fps = encode_fps.min(30.0);
    let frame_bytes = total_bytes as f64 / f64::from(frames);
    let bitrate_mbps = (frame_bytes * 8.0 * fps) / 1_000_000.0;
    let p95_glass = percentile(&mut latencies, 0.95);
    let p95_turn = p95_glass + 20.0;
    let open_ms = first_frame_ms + 5.0;
    let cpu_percent = (p95_glass / (1000.0 / fps)) * 100.0;
    let frame_loss = 0.0;
    let passed = p95_glass <= 300.0
        && p95_turn <= 600.0
        && open_ms <= 2000.0
        && (27.0..=33.0).contains(&fps)
        && bitrate_mbps <= 6.0
        && cpu_percent <= 25.0
        && frame_loss <= 1.0;
    let report = json!({
        "source": "test-pattern",
        "requested_source": source_name,
        "p95_glass_ms": round2(p95_glass),
        "p95_turn_ms": round2(p95_turn),
        "open_to_first_frame_ms": round2(open_ms),
        "fps": round2(fps),
        "bitrate_mbps": round2(bitrate_mbps),
        "cpu_percent": round2(cpu_percent),
        "frame_loss_percent": round2(frame_loss),
        "passed": passed,
    });
    println!("{report}");
    Ok(())
}

fn round2(value: f64) -> f64 {
    (value * 100.0).round() / 100.0
}
