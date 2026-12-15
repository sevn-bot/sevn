//! The global hotkey: the GlobalShortcuts portal on Wayland, an X11 grab otherwise, and a
//! documented compositor bind when neither works (plan 0072 D5).

use std::time::Duration;

use serde::{Deserialize, Serialize};

pub const DEFAULT_ACCELERATOR: &str = "Super+Shift+S";
pub const HYPRLAND_BIND: &str = "bind = SUPER SHIFT, S, exec, sevn-app --toggle";
pub const OMARCHY_BIND: &str = "hl.unbind(\"SUPER + SHIFT + S\")\no.bind(\"SUPER + SHIFT + S\", \"sevn\", \"sevn-app --toggle\")";
pub const GNOME_STEPS: &str = "Settings → Keyboard → View and Customize Shortcuts → Custom Shortcuts → Add: name \"sevn\", command \"sevn-app --toggle\", shortcut Super+Shift+S";

/// The portal shortcut id and its preferred trigger (XDG shortcuts syntax).
pub const PORTAL_SHORTCUT_ID: &str = "toggle";
pub const PORTAL_TRIGGER: &str = "LOGO+SHIFT+s";

const PORTAL_DEST: &str = "org.freedesktop.portal.Desktop";
const PORTAL_PATH: &str = "/org/freedesktop/portal/desktop";
const GLOBAL_SHORTCUTS: &str = "org.freedesktop.portal.GlobalShortcuts";
const DBUS_TIMEOUT: Duration = Duration::from_secs(2);

#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub struct HotkeyEnv {
    pub wayland: bool,
    pub global_shortcuts_portal: bool,
    pub x11_display: bool,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "mode", rename_all = "snake_case")]
pub enum HotkeyMode {
    Portal,
    X11,
    Fallback {
        hyprland: String,
        omarchy: String,
        gnome: String,
    },
}

impl HotkeyMode {
    /// What Settings shows when the app cannot bind the key itself.
    pub fn fallback() -> Self {
        Self::Fallback {
            hyprland: HYPRLAND_BIND.to_owned(),
            omarchy: OMARCHY_BIND.to_owned(),
            gnome: GNOME_STEPS.to_owned(),
        }
    }
}

/// Wayland with the portal → Portal; an X11 session → X11; anything else → Fallback.
pub fn choose_mode(env: &HotkeyEnv) -> HotkeyMode {
    if env.wayland && env.global_shortcuts_portal {
        HotkeyMode::Portal
    } else if !env.wayland && env.x11_display {
        HotkeyMode::X11
    } else {
        HotkeyMode::fallback()
    }
}

fn set(name: &str) -> bool {
    std::env::var_os(name).is_some_and(|value| !value.is_empty())
}

/// The session this process runs in, and whether the portal offers GlobalShortcuts.
pub async fn detect_env() -> HotkeyEnv {
    let wayland = std::env::var("XDG_SESSION_TYPE").is_ok_and(|kind| kind == "wayland")
        || set("WAYLAND_DISPLAY");
    let global_shortcuts_portal = match zbus::Connection::session().await {
        Ok(conn) => portal_has_global_shortcuts(&conn).await,
        Err(_) => false,
    };
    HotkeyEnv {
        wayland,
        global_shortcuts_portal,
        x11_display: set("DISPLAY"),
    }
}

async fn portal_has_global_shortcuts(conn: &zbus::Connection) -> bool {
    let call = conn.call_method(
        Some(PORTAL_DEST),
        PORTAL_PATH,
        Some("org.freedesktop.DBus.Properties"),
        "Get",
        &(GLOBAL_SHORTCUTS, "version"),
    );
    matches!(tokio::time::timeout(DBUS_TIMEOUT, call).await, Ok(Ok(_)))
}

/// Binds the toggle shortcut through the portal and calls `on_toggle` on every activation.
/// Returns once the binding is in place; the listener keeps running in the background.
pub async fn bind_portal<F>(on_toggle: F) -> Result<(), String>
where
    F: Fn() + Send + Sync + 'static,
{
    use ashpd::desktop::global_shortcuts::{GlobalShortcuts, NewShortcut};
    use futures_util::StreamExt;

    let portal = GlobalShortcuts::new().await.map_err(|e| e.to_string())?;
    let session = portal
        .create_session(Default::default())
        .await
        .map_err(|e| e.to_string())?;
    let shortcut =
        NewShortcut::new(PORTAL_SHORTCUT_ID, "Show or hide sevn").preferred_trigger(PORTAL_TRIGGER);
    portal
        .bind_shortcuts(&session, &[shortcut], None, Default::default())
        .await
        .and_then(|request| request.response())
        .map_err(|e| e.to_string())?;
    let mut activated = portal
        .receive_activated()
        .await
        .map_err(|e| e.to_string())?;
    tauri::async_runtime::spawn(async move {
        // The session lives as long as this listener.
        let _session = session;
        while let Some(event) = activated.next().await {
            if event.shortcut_id() == PORTAL_SHORTCUT_ID {
                on_toggle();
            }
        }
    });
    Ok(())
}
