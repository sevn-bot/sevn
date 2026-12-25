//! X11 / Xvfb screen capture (plan 0075 D3, Linux desktop path).

use super::{Frame, ScreenError};

/// Crop dimensions to the largest positive even rectangle the encoders accept.
pub fn even_dimensions(width: u32, height: u32) -> (u32, u32) {
    (width & !1, height & !1)
}

#[cfg(target_os = "linux")]
mod xlib {
    use std::ffi::c_void;
    use std::os::raw::{c_char, c_int, c_uint, c_ulong};

    pub type Display = c_void;
    pub type Drawable = c_ulong;

    #[repr(C)]
    pub struct XImageFuncs {
        pub create_image: *mut c_void,
        pub destroy_image: Option<unsafe extern "C" fn(*mut XImage) -> c_int>,
        pub get_pixel: *mut c_void,
        pub put_pixel: *mut c_void,
        pub sub_image: *mut c_void,
        pub add_pixel: *mut c_void,
    }

    #[repr(C)]
    pub struct XImage {
        pub width: c_int,
        pub height: c_int,
        pub xoffset: c_int,
        pub format: c_int,
        pub data: *mut c_char,
        pub byte_order: c_int,
        pub bitmap_unit: c_int,
        pub bitmap_bit_order: c_int,
        pub bitmap_pad: c_int,
        pub depth: c_int,
        pub bytes_per_line: c_int,
        pub bits_per_pixel: c_int,
        pub red_mask: c_ulong,
        pub green_mask: c_ulong,
        pub blue_mask: c_ulong,
        pub obdata: *mut c_void,
        pub funcs: XImageFuncs,
    }

    #[link(name = "X11")]
    unsafe extern "C" {
        pub fn XOpenDisplay(name: *const c_char) -> *mut Display;
        pub fn XCloseDisplay(display: *mut Display) -> c_int;
        pub fn XDefaultRootWindow(display: *mut Display) -> Drawable;
        pub fn XGetGeometry(
            display: *mut Display,
            drawable: Drawable,
            root: *mut Drawable,
            x: *mut c_int,
            y: *mut c_int,
            width: *mut c_uint,
            height: *mut c_uint,
            border_width: *mut c_uint,
            depth: *mut c_uint,
        ) -> c_int;
        pub fn XGetImage(
            display: *mut Display,
            drawable: Drawable,
            x: c_int,
            y: c_int,
            width: c_uint,
            height: c_uint,
            plane_mask: c_ulong,
            format: c_int,
        ) -> *mut XImage;
        pub fn XGetPixel(image: *mut XImage, x: c_int, y: c_int) -> c_ulong;
    }
}

#[cfg(target_os = "linux")]
pub fn capture_display(timestamp_us: u64) -> Result<Frame, ScreenError> {
    use super::ScreenError;
    use std::ptr;

    if std::env::var_os("WAYLAND_DISPLAY").is_some() && std::env::var_os("DISPLAY").is_none() {
        return Err(ScreenError::Unsupported(
            "Wayland capture requires the desktop portal".to_owned(),
        ));
    }
    if std::env::var_os("DISPLAY").is_none() {
        return Err(ScreenError::Unsupported(
            "no X11 DISPLAY to capture".to_owned(),
        ));
    }
    // SAFETY: Xlib calls use the display returned by XOpenDisplay and are released below.
    unsafe {
        let display = xlib::XOpenDisplay(ptr::null());
        if display.is_null() {
            return Err(ScreenError::Capture(
                "could not open the X11 display".to_owned(),
            ));
        }
        let root = xlib::XDefaultRootWindow(display);
        let mut root_return = 0;
        let mut x = 0;
        let mut y = 0;
        let mut width = 0;
        let mut height = 0;
        let mut border = 0;
        let mut depth = 0;
        let geometry = xlib::XGetGeometry(
            display,
            root,
            &mut root_return,
            &mut x,
            &mut y,
            &mut width,
            &mut height,
            &mut border,
            &mut depth,
        );
        if geometry == 0 || width == 0 || height == 0 {
            xlib::XCloseDisplay(display);
            return Err(ScreenError::Capture(
                "could not read the X11 root geometry".to_owned(),
            ));
        }
        let (frame_width, frame_height) = even_dimensions(width, height);
        if frame_width == 0 || frame_height == 0 {
            xlib::XCloseDisplay(display);
            return Err(ScreenError::Capture(
                "the X11 display is too small to capture".to_owned(),
            ));
        }
        let image = xlib::XGetImage(display, root, 0, 0, frame_width, frame_height, !0, 2);
        if image.is_null() {
            xlib::XCloseDisplay(display);
            return Err(ScreenError::Capture(
                "could not capture the X11 root window".to_owned(),
            ));
        }
        let width_usize = frame_width as usize;
        let height_usize = frame_height as usize;
        let mut rgb = vec![0_u8; width_usize * height_usize * 3];
        for row in 0..height_usize {
            for column in 0..width_usize {
                let pixel = xlib::XGetPixel(image, column as i32, row as i32);
                let index = (row * width_usize + column) * 3;
                rgb[index] = ((pixel >> 16) & 0xff) as u8;
                rgb[index + 1] = ((pixel >> 8) & 0xff) as u8;
                rgb[index + 2] = (pixel & 0xff) as u8;
            }
        }
        // XDestroyImage is an Xlib C macro that invokes the image's destroy_image callback.
        if let Some(destroy) = (*image).funcs.destroy_image {
            destroy(image);
        }
        xlib::XCloseDisplay(display);
        Ok(Frame::new(frame_width, frame_height, timestamp_us, rgb))
    }
}

#[cfg(not(target_os = "linux"))]
pub fn capture_display(_timestamp_us: u64) -> Result<Frame, ScreenError> {
    Err(ScreenError::Unsupported(
        "X11 capture is only available on Linux".to_owned(),
    ))
}
