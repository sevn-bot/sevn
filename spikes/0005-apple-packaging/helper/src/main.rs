use std::env;
use std::ffi::c_void;
use std::process::ExitCode;

type CFTypeRef = *const c_void;

#[link(name = "CoreGraphics", kind = "framework")]
unsafe extern "C" {
    fn CGPreflightScreenCaptureAccess() -> bool;
    fn CGRequestScreenCaptureAccess() -> bool;
}

#[link(name = "ApplicationServices", kind = "framework")]
unsafe extern "C" {
    fn AXIsProcessTrusted() -> bool;
    fn AXIsProcessTrustedWithOptions(options: CFTypeRef) -> bool;
    static kAXTrustedCheckOptionPrompt: CFTypeRef;
}

#[link(name = "CoreFoundation", kind = "framework")]
unsafe extern "C" {
    static kCFBooleanTrue: CFTypeRef;
    static kCFTypeDictionaryKeyCallBacks: c_void;
    static kCFTypeDictionaryValueCallBacks: c_void;
    fn CFDictionaryCreate(
        allocator: CFTypeRef,
        keys: *const CFTypeRef,
        values: *const CFTypeRef,
        count: isize,
        key_callbacks: *const c_void,
        value_callbacks: *const c_void,
    ) -> CFTypeRef;
    fn CFRelease(value: CFTypeRef);
}

fn word(value: bool) -> &'static str {
    if value {
        "true"
    } else {
        "false"
    }
}

fn probe() {
    let screen = unsafe { CGPreflightScreenCaptureAccess() };
    let trusted = unsafe { AXIsProcessTrusted() };
    println!("screen_capture={}", word(screen));
    println!("accessibility={}", word(trusted));
}

/// Ask for both permissions. macOS shows a prompt only when the permission
/// is undecided; the prompt names the responsible app, which is what the
/// spike records.
fn request() {
    let screen = unsafe { CGRequestScreenCaptureAccess() };
    let trusted = unsafe {
        let keys = [kAXTrustedCheckOptionPrompt];
        let values = [kCFBooleanTrue];
        let options = CFDictionaryCreate(
            std::ptr::null(),
            keys.as_ptr(),
            values.as_ptr(),
            1,
            &kCFTypeDictionaryKeyCallBacks,
            &kCFTypeDictionaryValueCallBacks,
        );
        let trusted = AXIsProcessTrustedWithOptions(options);
        if !options.is_null() {
            CFRelease(options);
        }
        trusted
    };
    println!("pid={}", std::process::id());
    println!("screen_capture={}", word(screen));
    println!("accessibility={}", word(trusted));
}

fn main() -> ExitCode {
    match env::args().nth(1).as_deref() {
        Some("--health") => ExitCode::SUCCESS,
        Some("--probe-tcc") => {
            probe();
            ExitCode::SUCCESS
        }
        Some("--request-tcc") => {
            request();
            // Stay alive while macOS shows the prompt, so the request is not
            // dropped with its process (the launch agent path exits at once).
            if env::args().nth(2).as_deref() == Some("--hold") {
                let secs = env::args().nth(3).and_then(|v| v.parse().ok()).unwrap_or(30);
                std::thread::sleep(std::time::Duration::from_secs(secs));
            }
            ExitCode::SUCCESS
        }
        _ => {
            eprintln!("usage: sevn-helper --health | --probe-tcc | --request-tcc [--hold SECONDS]");
            ExitCode::from(2)
        }
    }
}
