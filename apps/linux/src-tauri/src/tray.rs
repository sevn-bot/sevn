//! The tray icon: reachability dot and waiting count (plan 0072 D5).
//!
//! Linux trays are StatusNotifierItems: they show only when a StatusNotifier host runs (waybar's
//! tray, quickshell on Omarchy, GNOME's AppIndicator extension). Without one the tray is skipped.
//! AppIndicator ignores tooltips, so the status line is the menu's first (disabled) item and the
//! waiting count is the icon's label.

use std::time::Duration;

use serde::{Deserialize, Serialize};
use tauri::image::Image;
use tauri::menu::{CheckMenuItem, Menu, MenuItem, PredefinedMenuItem};
use tauri::tray::{TrayIcon, TrayIconBuilder};
use tauri::{AppHandle, Runtime};

const WATCHER: &str = "org.kde.StatusNotifierWatcher";
const WATCHER_PATH: &str = "/StatusNotifierWatcher";
const DBUS_TIMEOUT: Duration = Duration::from_secs(2);

pub const MENU_OPEN: &str = "open";
pub const MENU_PAUSE: &str = "pause";
pub const MENU_QUIT: &str = "quit";
const MENU_STATUS: &str = "status";

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum TrayStatus {
    All,
    Some,
    None,
}

/// `All` when every paired host is reachable, `None` when none is (or none is paired).
pub fn status_for(reachable: usize, total: usize) -> TrayStatus {
    if total == 0 || reachable == 0 {
        TrayStatus::None
    } else if reachable >= total {
        TrayStatus::All
    } else {
        TrayStatus::Some
    }
}

pub fn tooltip(status: TrayStatus, waiting: u32) -> String {
    let hosts = match status {
        TrayStatus::All => "all hosts reachable",
        TrayStatus::Some => "some hosts reachable",
        TrayStatus::None => "no hosts reachable",
    };
    format!("sevn: {hosts}, {waiting} waiting")
}

/// Whether a StatusNotifier host would show the icon: the watcher exists and reports
/// `IsStatusNotifierHostRegistered`. Any failure or a slow bus is `false`.
pub async fn host_present(conn: &zbus::Connection) -> bool {
    let call = conn.call_method(
        Some(WATCHER),
        WATCHER_PATH,
        Some("org.freedesktop.DBus.Properties"),
        "Get",
        &(WATCHER, "IsStatusNotifierHostRegistered"),
    );
    let Ok(Ok(reply)) = tokio::time::timeout(DBUS_TIMEOUT, call).await else {
        return false;
    };
    reply
        .body()
        .deserialize::<zbus::zvariant::OwnedVariant>()
        .ok()
        .and_then(|value| bool::try_from(value).ok())
        .unwrap_or(false)
}

/// A filled dot in the status colour (green, amber, grey), 32×32 RGBA.
pub fn dot(status: TrayStatus) -> Image<'static> {
    const SIZE: usize = 32;
    let (r, g, b) = match status {
        TrayStatus::All => (0x22, 0xc5, 0x5e),
        TrayStatus::Some => (0xf5, 0x9e, 0x0b),
        TrayStatus::None => (0x71, 0x71, 0x7a),
    };
    let centre = (SIZE as f32 - 1.0) / 2.0;
    let radius = SIZE as f32 * 0.4;
    let mut rgba = vec![0_u8; SIZE * SIZE * 4];
    for (index, pixel) in rgba.chunks_exact_mut(4).enumerate() {
        let (x, y) = ((index % SIZE) as f32, (index / SIZE) as f32);
        if (x - centre).powi(2) + (y - centre).powi(2) <= radius * radius {
            pixel.copy_from_slice(&[r, g, b, 0xff]);
        }
    }
    Image::new_owned(rgba, SIZE as u32, SIZE as u32)
}

/// The live tray icon and the menu items it updates.
pub struct Tray<R: Runtime> {
    icon: TrayIcon<R>,
    status: MenuItem<R>,
    pub pause: CheckMenuItem<R>,
}

impl<R: Runtime> Tray<R> {
    /// Builds the icon with the Open / Pause notifications / Quit menu. Menu clicks go to the
    /// app's menu-event handler by id ([`MENU_OPEN`], [`MENU_PAUSE`], [`MENU_QUIT`]).
    pub fn build(app: &AppHandle<R>) -> tauri::Result<Self> {
        let status = MenuItem::with_id(
            app,
            MENU_STATUS,
            tooltip(TrayStatus::None, 0),
            false,
            None::<&str>,
        )?;
        let open = MenuItem::with_id(app, MENU_OPEN, "Open", true, None::<&str>)?;
        let pause = CheckMenuItem::with_id(
            app,
            MENU_PAUSE,
            "Pause notifications",
            true,
            false,
            None::<&str>,
        )?;
        let quit = MenuItem::with_id(app, MENU_QUIT, "Quit", true, None::<&str>)?;
        let separator = PredefinedMenuItem::separator(app)?;
        let menu = Menu::with_items(app, &[&status, &separator, &open, &pause, &quit])?;
        let icon = TrayIconBuilder::with_id("sevn")
            .icon(dot(TrayStatus::None))
            .tooltip(tooltip(TrayStatus::None, 0))
            .menu(&menu)
            .build(app)?;
        Ok(Self {
            icon,
            status,
            pause,
        })
    }

    pub fn set(&self, status: TrayStatus, waiting: u32) -> tauri::Result<()> {
        let text = tooltip(status, waiting);
        self.icon.set_icon(Some(dot(status)))?;
        self.icon.set_tooltip(Some(&text))?;
        self.icon
            .set_title((waiting > 0).then(|| waiting.to_string()))?;
        self.status.set_text(text)
    }
}
