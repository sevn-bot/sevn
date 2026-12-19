//! The global hotkey: the GlobalShortcuts portal on Wayland, an X11 grab otherwise, and a
//! documented compositor bind when neither works (plan 0072 D5).

use serde::{Deserialize, Serialize};

pub const DEFAULT_ACCELERATOR: &str = "Super+Shift+S";
pub const HYPRLAND_BIND: &str = "bind = SUPER SHIFT, S, exec, sevn-app --toggle";
pub const OMARCHY_BIND: &str = "hl.unbind(\"SUPER + SHIFT + S\")\no.bind(\"SUPER + SHIFT + S\", \"sevn\", \"sevn-app --toggle\")";
pub const GNOME_STEPS: &str = "Settings → Keyboard → View and Customize Shortcuts → Custom Shortcuts → Add: name \"sevn\", command \"sevn-app --toggle\", shortcut Super+Shift+S";

/// The portal shortcut id and its preferred trigger (XDG shortcuts syntax).
pub const PORTAL_SHORTCUT_ID: &str = "toggle";
pub const PORTAL_TRIGGER: &str = "LOGO+SHIFT+s";
/// The app id the hotkey registers with the portal (`tauri.conf.json` identifier); Hyprland
/// names the shortcut `<app id>:<shortcut id>`.
pub const APP_ID: &str = "bot.sevn.app";
/// Hyprland only fires a portal shortcut through a `global` bind; Omarchy also binds the key
/// itself, so its form unbinds that first.
pub const HYPRLAND_GLOBAL_BIND: &str = "bind = SUPER SHIFT, S, global, bot.sevn.app:toggle";
pub const OMARCHY_GLOBAL_BIND: &str = "hl.unbind(\"SUPER + SHIFT + S\")\nhl.bind(\"SUPER + SHIFT + S\", hl.dsp.global(\"bot.sevn.app:toggle\"))";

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

/// What `hotkey_status` returns: the mode, plus the `global` bind lines when the portal
/// shortcut runs under Hyprland (the compositor fires it only through such a bind).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct HotkeyStatus {
    #[serde(flatten)]
    pub mode: HotkeyMode,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub hyprland_global: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub omarchy_global: Option<String>,
}

impl HotkeyStatus {
    /// `mode` as Settings shows it; `hyprland` is whether the session runs under Hyprland.
    pub fn new(mode: HotkeyMode, hyprland: bool) -> Self {
        let global = hyprland && mode == HotkeyMode::Portal;
        Self {
            mode,
            hyprland_global: global.then(|| HYPRLAND_GLOBAL_BIND.to_owned()),
            omarchy_global: global.then(|| OMARCHY_GLOBAL_BIND.to_owned()),
        }
    }
}

/// True under Hyprland (it sets `HYPRLAND_INSTANCE_SIGNATURE` for its clients).
pub fn on_hyprland() -> bool {
    set("HYPRLAND_INSTANCE_SIGNATURE")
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
        Ok(conn) => crate::portals::has_interface(&conn, crate::portals::GLOBAL_SHORTCUTS).await,
        Err(_) => false,
    };
    HotkeyEnv {
        wayland,
        global_shortcuts_portal,
        x11_display: set("DISPLAY"),
    }
}

/// Binds the toggle shortcut through the portal and calls `on_toggle` on every activation.
/// Returns once the binding is in place; the listener keeps running in the background.
pub async fn bind_portal<F>(on_toggle: F) -> Result<(), String>
where
    F: Fn() + Send + Sync + 'static,
{
    use ashpd::desktop::global_shortcuts::{GlobalShortcuts, NewShortcut};
    use futures_util::StreamExt;

    // A host app has no app id of its own. Registering `bot.sevn.app` (the portal looks up
    // `bot.sevn.app.desktop`) names the shortcut `bot.sevn.app:toggle`, which a Hyprland
    // `global` bind needs. If the portal refuses, the bind line would name nothing, so the
    // hotkey falls back to the manual bind (plan 0072 F4).
    let app_id = ashpd::AppID::try_from(APP_ID).map_err(|e| e.to_string())?;
    ashpd::register_host_app(app_id)
        .await
        .map_err(|e| format!("the portal did not register {APP_ID}: {e}"))?;
    let portal = GlobalShortcuts::new().await.map_err(|e| e.to_string())?;
    let session = portal
        .create_session(Default::default())
        .await
        .map_err(|e| e.to_string())?;
    // Subscribe before binding so a press right after the portal accepts the shortcut is seen.
    let mut activated = portal
        .receive_activated()
        .await
        .map_err(|e| e.to_string())?;
    let shortcut =
        NewShortcut::new(PORTAL_SHORTCUT_ID, "Show or hide sevn").preferred_trigger(PORTAL_TRIGGER);
    portal
        .bind_shortcuts(&session, &[shortcut], None, Default::default())
        .await
        .and_then(|request| request.response())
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
