//! X11 / Xvfb screen capture (plan 0075 D3, Linux desktop path).

use super::{Frame, ScreenError};

/// Largest frame sent to the software H.264 encoder from an X11 desktop.
pub const MAX_CAPTURE_WIDTH: u32 = 1920;
pub const MAX_CAPTURE_HEIGHT: u32 = 1200;

/// Crop dimensions to the largest positive even rectangle the encoders accept.
pub fn even_dimensions(width: u32, height: u32) -> (u32, u32) {
    (width & !1, height & !1)
}

/// Largest even rectangle within the capture bounds that preserves the source aspect ratio.
pub fn target_dimensions(width: u32, height: u32) -> (u32, u32) {
    let (width, height) = even_dimensions(width, height);
    if width == 0 || height == 0 {
        return (0, 0);
    }
    if width <= MAX_CAPTURE_WIDTH && height <= MAX_CAPTURE_HEIGHT {
        return (width, height);
    }
    let (target_width, target_height) = if u64::from(width) * u64::from(MAX_CAPTURE_HEIGHT)
        >= u64::from(height) * u64::from(MAX_CAPTURE_WIDTH)
    {
        (
            MAX_CAPTURE_WIDTH,
            (u64::from(height) * u64::from(MAX_CAPTURE_WIDTH) / u64::from(width)) as u32,
        )
    } else {
        (
            (u64::from(width) * u64::from(MAX_CAPTURE_HEIGHT) / u64::from(height)) as u32,
            MAX_CAPTURE_HEIGHT,
        )
    };
    ((target_width & !1).max(2), (target_height & !1).max(2))
}

/// The pixel layout of a ZPixmap `XImage`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct PixelLayout {
    pub bits_per_pixel: u32,
    pub byte_order: i32,
    pub red_mask: u32,
    pub green_mask: u32,
    pub blue_mask: u32,
}

/// Convert contiguous ZPixmap rows into an RGB8 frame bounded by the target dimensions.
pub fn decode_rows(
    data: &[u8],
    row_stride: usize,
    source_width: u32,
    source_height: u32,
    target_width: u32,
    target_height: u32,
    layout: PixelLayout,
) -> Result<Vec<u8>, ScreenError> {
    if source_width == 0 || source_height == 0 || target_width == 0 || target_height == 0 {
        return Err(ScreenError::Capture(
            "the X11 image has no pixels".to_owned(),
        ));
    }
    if !(8..=32).contains(&layout.bits_per_pixel) || !layout.bits_per_pixel.is_multiple_of(8) {
        return Err(ScreenError::Capture(format!(
            "unsupported X11 pixel layout ({} bits per pixel)",
            layout.bits_per_pixel
        )));
    }
    if layout.byte_order != 0 && layout.byte_order != 1 {
        return Err(ScreenError::Capture(
            "unsupported X11 byte order".to_owned(),
        ));
    }
    let bytes_per_pixel = (layout.bits_per_pixel / 8) as usize;
    let row_bytes = (source_width as usize)
        .checked_mul(bytes_per_pixel)
        .ok_or_else(|| ScreenError::Capture("X11 image row is too large".to_owned()))?;
    if row_stride < row_bytes {
        return Err(ScreenError::Capture(
            "X11 image rows are shorter than the image width".to_owned(),
        ));
    }
    let needed = row_stride
        .checked_mul(source_height as usize)
        .ok_or_else(|| ScreenError::Capture("X11 image is too large".to_owned()))?;
    if data.len() < needed {
        return Err(ScreenError::Capture(
            "X11 image data is truncated".to_owned(),
        ));
    }
    let target_width_usize = target_width as usize;
    let target_height_usize = target_height as usize;
    let source_width_usize = source_width as usize;
    let source_height_usize = source_height as usize;
    let mut rgb = vec![0_u8; target_width_usize * target_height_usize * 3];
    for target_y in 0..target_height_usize {
        let source_y = ((target_y * 2 + 1) * source_height_usize) / (target_height_usize * 2);
        let row_start = source_y * row_stride;
        let row = &data[row_start..row_start + row_bytes];
        let out_row = target_y * target_width_usize * 3;
        for target_x in 0..target_width_usize {
            let source_x = ((target_x * 2 + 1) * source_width_usize) / (target_width_usize * 2);
            let pixel = read_pixel(row, source_x, bytes_per_pixel, layout);
            let index = out_row + target_x * 3;
            rgb[index] = channel(pixel, layout.red_mask);
            rgb[index + 1] = channel(pixel, layout.green_mask);
            rgb[index + 2] = channel(pixel, layout.blue_mask);
        }
    }
    Ok(rgb)
}

fn read_pixel(row: &[u8], x: usize, bytes_per_pixel: usize, layout: PixelLayout) -> u32 {
    let start = x * bytes_per_pixel;
    let bytes = &row[start..start + bytes_per_pixel];
    let mut value = 0_u32;
    if layout.byte_order == 0 {
        for (index, byte) in bytes.iter().enumerate() {
            value |= u32::from(*byte) << (index * 8);
        }
    } else {
        for byte in bytes {
            value = (value << 8) | u32::from(*byte);
        }
    }
    if layout.bits_per_pixel < 32 {
        value & ((1_u32 << layout.bits_per_pixel) - 1)
    } else {
        value
    }
}

fn channel(pixel: u32, mask: u32) -> u8 {
    if mask == 0 {
        return 0;
    }
    let shift = mask.trailing_zeros();
    let max = u64::from(mask >> shift);
    let value = u64::from((pixel & mask) >> shift);
    ((value * 255 + max / 2) / max) as u8
}

#[cfg(target_os = "linux")]
mod xlib {
    use std::ffi::c_void;
    use std::os::raw::{c_char, c_int, c_uint, c_ulong};
    use std::sync::{Mutex, MutexGuard, OnceLock, PoisonError};

    use libloading::Library;

    pub type Display = c_void;
    pub type Drawable = c_ulong;

    #[repr(C)]
    pub struct XImageFuncs {
        _create_image: *mut c_void,
        pub destroy_image: Option<unsafe extern "C" fn(*mut XImage) -> c_int>,
        _get_pixel: *mut c_void,
        _put_pixel: *mut c_void,
        _sub_image: *mut c_void,
        _add_pixel: *mut c_void,
    }

    #[repr(C)]
    pub struct XImage {
        pub width: c_int,
        pub height: c_int,
        _xoffset: c_int,
        _format: c_int,
        pub data: *mut c_char,
        pub byte_order: c_int,
        _bitmap_unit: c_int,
        _bitmap_bit_order: c_int,
        _bitmap_pad: c_int,
        _depth: c_int,
        pub bytes_per_line: c_int,
        pub bits_per_pixel: c_int,
        pub red_mask: c_ulong,
        pub green_mask: c_ulong,
        pub blue_mask: c_ulong,
        _obdata: *mut c_void,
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
    pub type ErrorHandler = unsafe extern "C" fn(*mut Display, *mut c_void) -> c_int;
    pub type SetErrorHandler = unsafe extern "C" fn(Option<ErrorHandler>) -> Option<ErrorHandler>;
    type IoErrorHandler = unsafe extern "C" fn(*mut Display) -> c_int;
    type SetIoErrorHandler = unsafe extern "C" fn(Option<IoErrorHandler>) -> Option<IoErrorHandler>;
    type IoErrorExitHandler = unsafe extern "C" fn(*mut Display, *mut c_void);
    type SetIoErrorExitHandler =
        unsafe extern "C" fn(*mut Display, Option<IoErrorExitHandler>, *mut c_void);

    /// Xlib's own handler exits the process, for example when the desktop is resized
    /// between reading its size and its pixels. The failed call already returns null.
    unsafe extern "C" fn ignore_error(_display: *mut Display, _event: *mut c_void) -> c_int {
        0
    }

    unsafe extern "C" fn ignore_io_error(_display: *mut Display) -> c_int {
        0
    }

    /// Returning keeps the process alive when the X server goes away; the call that was
    /// waiting for it then fails, and only closing the display is allowed.
    unsafe extern "C" fn stay_alive(_display: *mut Display, _data: *mut c_void) {}

    pub struct Xlib {
        _library: Library,
        open_display: OpenDisplay,
        /// Missing before libX11 1.7, where a lost X server always ends the process.
        set_io_error_exit_handler: Option<SetIoErrorExitHandler>,
        close_display: CloseDisplay,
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
            let set_error_handler: SetErrorHandler = resolve(&library, "XSetErrorHandler")?;
            // SAFETY: the handler is a static function that never touches its arguments.
            unsafe { set_error_handler(Some(ignore_error)) };
            let set_io_error_handler: SetIoErrorHandler = resolve(&library, "XSetIOErrorHandler")?;
            // SAFETY: as above.
            unsafe { set_io_error_handler(Some(ignore_io_error)) };
            Ok(Self {
                set_io_error_exit_handler: resolve(&library, "XSetIOErrorExitHandler").ok(),
                open_display: resolve(&library, "XOpenDisplay")?,
                close_display: resolve(&library, "XCloseDisplay")?,
                default_root_window: resolve(&library, "XDefaultRootWindow")?,
                get_geometry: resolve(&library, "XGetGeometry")?,
                get_image: resolve(&library, "XGetImage")?,
                _library: library,
            })
        }

        pub fn open(&self) -> *mut Display {
            // SAFETY: a null name selects $DISPLAY; the handler is static and ignores its data.
            unsafe {
                let display = (self.open_display)(std::ptr::null());
                if !display.is_null()
                    && let Some(set_handler) = self.set_io_error_exit_handler
                {
                    set_handler(display, Some(stay_alive), std::ptr::null_mut());
                }
                display
            }
        }
    }

    /// The connection every viewer in this process shares. Xlib calls are made only while
    /// its lock is held, because Xlib is not safe to use from several threads at once.
    pub struct Connection(pub *mut Display);

    // SAFETY: the pointer is used only behind the `CONNECTION` lock.
    unsafe impl Send for Connection {}

    static CONNECTION: Mutex<Connection> = Mutex::new(Connection(std::ptr::null_mut()));

    pub fn connection() -> MutexGuard<'static, Connection> {
        CONNECTION.lock().unwrap_or_else(PoisonError::into_inner)
    }

    impl Connection {
        pub fn close(&mut self, xlib: &Xlib) {
            let display = std::mem::replace(&mut self.0, std::ptr::null_mut());
            if !display.is_null() {
                // SAFETY: the pointer came from `Xlib::open` and is forgotten above.
                unsafe { (xlib.close_display)(display) };
            }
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
    let mut connection = xlib::connection();
    if connection.0.is_null() {
        connection.0 = xlib.open();
    }
    if connection.0.is_null() {
        return Err(ScreenError::Capture(
            "could not open the X11 display".to_owned(),
        ));
    }
    let frame = capture_root(xlib, connection.0, timestamp_us);
    if frame.is_err() {
        // The X server may be gone; the next capture connects again.
        connection.close(xlib);
    }
    frame
}

/// Close the shared connection. A viewer that is still watching opens it again.
#[cfg(target_os = "linux")]
pub fn release_display() {
    if let Ok(xlib) = xlib::loaded() {
        xlib::connection().close(xlib);
    }
}

#[cfg(target_os = "linux")]
fn capture_root(
    xlib: &xlib::Xlib,
    display: *mut xlib::Display,
    timestamp_us: u64,
) -> Result<Frame, ScreenError> {
    // SAFETY: `display` is open and its lock is held; the image is released below.
    unsafe {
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
            return Err(ScreenError::Capture(
                "could not read the X11 root geometry".to_owned(),
            ));
        }
        let (frame_width, frame_height) = even_dimensions(width, height);
        if frame_width == 0 || frame_height == 0 {
            return Err(ScreenError::Capture(
                "the X11 display is too small to capture".to_owned(),
            ));
        }
        let image = (xlib.get_image)(display, root, 0, 0, frame_width, frame_height, !0, 2);
        if image.is_null() {
            return Err(ScreenError::Capture(
                "could not capture the X11 root window".to_owned(),
            ));
        }
        let result = (|| -> Result<Frame, ScreenError> {
            let header = &*image;
            if header.width < frame_width as i32 || header.height < frame_height as i32 {
                return Err(ScreenError::Capture(
                    "the X11 image is smaller than the captured desktop".to_owned(),
                ));
            }
            if header.data.is_null() {
                return Err(ScreenError::Capture(
                    "the X11 image has no pixel data".to_owned(),
                ));
            }
            let bits_per_pixel = u32::try_from(header.bits_per_pixel)
                .map_err(|_| ScreenError::Capture("unsupported X11 pixel layout".to_owned()))?;
            let byte_order = header.byte_order;
            let row_stride = usize::try_from(header.bytes_per_line)
                .map_err(|_| ScreenError::Capture("unsupported X11 image stride".to_owned()))?;
            let layout = PixelLayout {
                bits_per_pixel,
                byte_order,
                red_mask: u32::try_from(header.red_mask)
                    .map_err(|_| ScreenError::Capture("unsupported X11 red mask".to_owned()))?,
                green_mask: u32::try_from(header.green_mask)
                    .map_err(|_| ScreenError::Capture("unsupported X11 green mask".to_owned()))?,
                blue_mask: u32::try_from(header.blue_mask)
                    .map_err(|_| ScreenError::Capture("unsupported X11 blue mask".to_owned()))?,
            };
            let bytes = row_stride
                .checked_mul(frame_height as usize)
                .ok_or_else(|| ScreenError::Capture("X11 image is too large".to_owned()))?;
            let data = std::slice::from_raw_parts(header.data as *const u8, bytes);
            let (target_width, target_height) = target_dimensions(frame_width, frame_height);
            let rgb = decode_rows(
                data,
                row_stride,
                frame_width,
                frame_height,
                target_width,
                target_height,
                layout,
            )?;
            Ok(Frame::new(target_width, target_height, timestamp_us, rgb))
        })();
        // XDestroyImage is an Xlib C macro that invokes the image's destroy_image callback.
        if let Some(destroy) = (*image).funcs.destroy_image {
            destroy(image);
        }
        result
    }
}

#[cfg(not(target_os = "linux"))]
pub fn release_display() {}

#[cfg(not(target_os = "linux"))]
pub fn capture_display(_timestamp_us: u64) -> Result<Frame, ScreenError> {
    Err(ScreenError::Unsupported(
        "X11 capture is only available on Linux".to_owned(),
    ))
}
