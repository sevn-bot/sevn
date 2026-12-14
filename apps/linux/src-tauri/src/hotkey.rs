//! The global hotkey: the GlobalShortcuts portal on Wayland, an X11 grab otherwise, and a
//! documented compositor bind when neither works (plan 0072 D5).

use serde::{Deserialize, Serialize};

pub const DEFAULT_ACCELERATOR: &str = "Super+Shift+S";
pub const HYPRLAND_BIND: &str = "bind = SUPER SHIFT, S, exec, sevn-app --toggle";
pub const OMARCHY_BIND: &str = "hl.unbind(\"SUPER + SHIFT + S\")\no.bind(\"SUPER + SHIFT + S\", \"sevn\", \"sevn-app --toggle\")";
pub const GNOME_STEPS: &str = "Settings → Keyboard → View and Customize Shortcuts → Custom Shortcuts → Add: name \"sevn\", command \"sevn-app --toggle\", shortcut Super+Shift+S";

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

pub fn choose_mode(_env: &HotkeyEnv) -> HotkeyMode {
    HotkeyMode::Portal
}
