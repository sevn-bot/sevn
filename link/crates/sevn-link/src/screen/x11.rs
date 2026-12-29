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
    use std::sync::OnceLock;

    use libloading::Library;

    pub type Display = c_void;
    pub type Drawable = c_ulong;

    pub type GetPixel = unsafe extern "C" fn(*mut XImage, c_int, c_int) -> c_ulong;

    #[repr(C)]
    pub struct XImageFuncs {
        pub create_image: *mut c_void,
        pub destroy_image: Option<unsafe extern "C" fn(*mut XImage) -> c_int>,
        pub get_pixel: Option<GetPixel>,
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

    pub type OpenDisplay = unsafe extern "C" fn(*const c_char) -> *mut Display;
    pub type CloseDisplay = unsafe extern "C" fn(*mut Display) -> c_int;
    pub type DefaultRootWindow = unsafe extern "C" fn(*mut Display) -> Drawable;
    pub type GetGeometry = unsafe extern "C" fn(
        *mut Display,
        Drawable,
        *mut Drawable,
        *mut c_int,
        *mut c_int,
        *mut c_uint,
        *mut c_uint,
        *mut c_uint,
        *mut c_uint,
    ) -> c_int;
    pub type GetImage = unsafe extern "C" fn(
        *mut Display,
        Drawable,
        c_int,
        c_int,
        c_uint,
        c_uint,
        c_ulong,
        c_int,
    ) -> *mut XImage;
    pub struct Xlib {
        _library: Library,
        pub open_display: OpenDisplay,
        pub close_display: CloseDisplay,
        pub default_root_window: DefaultRootWindow,
        pub get_geometry: GetGeometry,
        pub get_image: GetImage,
    }

    fn resolve<T: Copy>(library: &Library, name: &str) -> Result<T, String> {
        let symbol = format!("{name}\0");
        // SAFETY: T is the C function-pointer type matching this libX11 symbol.
        unsafe {
            library
                .get::<T>(symbol.as_bytes())
                .map(|found| *found)
                .map_err(|_| format!("X11 capture requires libX11.so.6 with {name}"))
        }
    }

    impl Xlib {
        fn load() -> Result<Self, String> {
            // SAFETY: libX11 is loaded at run time; every symbol below is called with
            // the C ABI declared in its function-pointer type.
            let library = unsafe { Library::new("libX11.so.6") }.map_err(|_| {
                "X11 capture requires libX11.so.6, which is not installed".to_owned()
            })?;
            Ok(Self {
                open_display: resolve(&library, "XOpenDisplay")?,
                close_display: resolve(&library, "XCloseDisplay")?,
                default_root_window: resolve(&library, "XDefaultRootWindow")?,
                get_geometry: resolve(&library, "XGetGeometry")?,
                get_image: resolve(&library, "XGetImage")?,
                _library: library,
            })
        }
    }

    pub fn loaded() -> Result<&'static Xlib, String> {
        static XLIB: OnceLock<Result<Xlib, String>> = OnceLock::new();
        match XLIB.get_or_init(Xlib::load) {
            Ok(library) => Ok(library),
            Err(message) => Err(message.clone()),
        }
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
    let xlib = match xlib::loaded() {
        Ok(library) => library,
        Err(message) => return Err(ScreenError::Unsupported(message)),
    };
    // SAFETY: Xlib calls use the display returned by XOpenDisplay and are released below.
    unsafe {
        let display = (xlib.open_display)(ptr::null());
        if display.is_null() {
            return Err(ScreenError::Capture(
                "could not open the X11 display".to_owned(),
            ));
        }
        let root = (xlib.default_root_window)(display);
        let mut root_return = 0;
        let mut x = 0;
        let mut y = 0;
        let mut width = 0;
        let mut height = 0;
        let mut border = 0;
        let mut depth = 0;
        let geometry = (xlib.get_geometry)(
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
            (xlib.close_display)(display);
            return Err(ScreenError::Capture(
                "could not read the X11 root geometry".to_owned(),
            ));
        }
        let (frame_width, frame_height) = even_dimensions(width, height);
        if frame_width == 0 || frame_height == 0 {
            (xlib.close_display)(display);
            return Err(ScreenError::Capture(
                "the X11 display is too small to capture".to_owned(),
            ));
        }
        let image = (xlib.get_image)(display, root, 0, 0, frame_width, frame_height, !0, 2);
        if image.is_null() {
            (xlib.close_display)(display);
            return Err(ScreenError::Capture(
                "could not capture the X11 root window".to_owned(),
            ));
        }
        let Some(get_pixel) = (*image).funcs.get_pixel else {
            if let Some(destroy) = (*image).funcs.destroy_image {
                destroy(image);
            }
            (xlib.close_display)(display);
            return Err(ScreenError::Capture(
                "the X11 image has no pixel reader".to_owned(),
            ));
        };
        let width_usize = frame_width as usize;
        let height_usize = frame_height as usize;
        let mut rgb = vec![0_u8; width_usize * height_usize * 3];
        for row in 0..height_usize {
            for column in 0..width_usize {
                let pixel = get_pixel(image, column as i32, row as i32);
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
        (xlib.close_display)(display);
        Ok(Frame::new(frame_width, frame_height, timestamp_us, rgb))
    }
}

#[cfg(not(target_os = "linux"))]
pub fn capture_display(_timestamp_us: u64) -> Result<Frame, ScreenError> {
    Err(ScreenError::Unsupported(
        "X11 capture is only available on Linux".to_owned(),
    ))
}
