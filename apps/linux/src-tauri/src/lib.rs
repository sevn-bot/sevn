//! sevn desktop app for Linux (plan 0072): a Tauri 2 shell around the shared web UI.
//!
//! The webview reaches native features only through the commands in [`EXPOSED_COMMANDS`]
//! (D3). Command arguments are snake_case on the JS side.

pub mod autostart;
pub mod error;
pub mod hotkey;
pub mod keys;
pub mod notify;
pub mod portals;
pub mod profiles;
pub mod secret;
pub mod tray;

use base64::engine::general_purpose::URL_SAFE_NO_PAD;
use base64::Engine;
use tauri::State;

use error::{AppError, AppResult, ErrorCode};
use secret::SecretStore;

/// The only commands the webview may invoke. `build.rs` and `capabilities/default.json` list the
/// same names; a test keeps the three in step.
pub const EXPOSED_COMMANDS: &[&str] = &[
    "keys_create",
    "keys_sign",
    "keys_delete",
    "profiles_list",
    "profiles_put",
    "profiles_delete",
    "notify",
    "tray_set",
    "autostart_get",
    "autostart_set",
    "hotkey_status",
    "portal_status",
    "portal_screenshot",
    "portal_screencast_start",
    "portal_screencast_stop",
    "portal_file_choose",
    "portal_camera_open",
    "portal_location_get",
];

/// What a launch (first or second instance) asks for.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum LaunchAction {
    Focus,
    Toggle,
    Hidden,
}

pub fn launch_action(_args: &[String]) -> LaunchAction {
    LaunchAction::Focus
}

/// The Secret Service session, opened on the first command that needs it and shared after.
/// A failed connect is not cached, so the next command retries (the keyring may start later).
#[derive(Default)]
struct Store(tokio::sync::OnceCell<SecretStore>);

impl Store {
    async fn get(&self) -> AppResult<&SecretStore> {
        self.0.get_or_try_init(SecretStore::connect).await
    }
}

#[tauri::command(rename_all = "snake_case")]
async fn keys_create(store: State<'_, Store>, key_id: String) -> AppResult<String> {
    keys::create(store.get().await?, &key_id).await
}

#[tauri::command(rename_all = "snake_case")]
async fn keys_sign(
    store: State<'_, Store>,
    key_id: String,
    message_b64: String,
) -> AppResult<String> {
    let message = URL_SAFE_NO_PAD
        .decode(message_b64.as_bytes())
        .map_err(|_| {
            AppError::new(
                ErrorCode::InvalidInput,
                "message_b64 must be base64url without padding",
            )
        })?;
    keys::sign(store.get().await?, &key_id, &message).await
}

#[tauri::command(rename_all = "snake_case")]
async fn keys_delete(store: State<'_, Store>, key_id: String) -> AppResult<()> {
    keys::delete(store.get().await?, &key_id).await
}

#[tauri::command(rename_all = "snake_case")]
async fn profiles_list(store: State<'_, Store>) -> AppResult<Vec<serde_json::Value>> {
    profiles::list(store.get().await?).await
}

#[tauri::command(rename_all = "snake_case")]
async fn profiles_put(store: State<'_, Store>, profile: serde_json::Value) -> AppResult<()> {
    profiles::put(store.get().await?, profile).await
}

#[tauri::command(rename_all = "snake_case")]
async fn profiles_delete(store: State<'_, Store>, host_id: String) -> AppResult<()> {
    profiles::delete(store.get().await?, &host_id).await
}

#[tauri::command(rename_all = "snake_case")]
async fn notify(
    title: String,
    body: String,
    actions: Vec<notify::NotifyAction>,
    tag: String,
) -> AppResult<()> {
    let _ = (title, body, actions, tag);
    Err(AppError::not_implemented())
}

#[tauri::command(rename_all = "snake_case")]
async fn tray_set(status: tray::TrayStatus, waiting: u32) -> AppResult<()> {
    let _ = (status, waiting);
    Err(AppError::not_implemented())
}

#[tauri::command(rename_all = "snake_case")]
async fn autostart_get() -> AppResult<bool> {
    Err(AppError::not_implemented())
}

#[tauri::command(rename_all = "snake_case")]
async fn autostart_set(enabled: bool) -> AppResult<()> {
    let _ = enabled;
    Err(AppError::not_implemented())
}

#[tauri::command(rename_all = "snake_case")]
async fn hotkey_status() -> AppResult<hotkey::HotkeyMode> {
    Err(AppError::not_implemented())
}

#[tauri::command(rename_all = "snake_case")]
async fn portal_status() -> AppResult<portals::PortalStatus> {
    Err(AppError::not_implemented())
}

#[tauri::command(rename_all = "snake_case")]
async fn portal_screenshot() -> AppResult<String> {
    Err(AppError::not_implemented())
}

#[tauri::command(rename_all = "snake_case")]
async fn portal_screencast_start(
    types: Vec<portals::SourceType>,
    persist: bool,
) -> AppResult<portals::ScreencastSession> {
    let _ = (types, persist);
    Err(AppError::not_implemented())
}

#[tauri::command(rename_all = "snake_case")]
async fn portal_screencast_stop(session_id: String) -> AppResult<()> {
    let _ = session_id;
    Err(AppError::not_implemented())
}

#[tauri::command(rename_all = "snake_case")]
async fn portal_file_choose(
    multiple: bool,
    filters: Vec<portals::FileFilter>,
) -> AppResult<Vec<String>> {
    let _ = (multiple, filters);
    Err(AppError::not_implemented())
}

#[tauri::command(rename_all = "snake_case")]
async fn portal_camera_open() -> AppResult<u32> {
    Err(AppError::not_implemented())
}

#[tauri::command(rename_all = "snake_case")]
async fn portal_location_get(accuracy: portals::Accuracy) -> AppResult<portals::Location> {
    let _ = accuracy;
    Err(AppError::not_implemented())
}

/// Builds and runs the app. Exits the process when the last window closes.
pub fn run() {
    tauri::Builder::default()
        .manage(Store::default())
        .invoke_handler(tauri::generate_handler![
            keys_create,
            keys_sign,
            keys_delete,
            profiles_list,
            profiles_put,
            profiles_delete,
            notify,
            tray_set,
            autostart_get,
            autostart_set,
            hotkey_status,
            portal_status,
            portal_screenshot,
            portal_screencast_start,
            portal_screencast_stop,
            portal_file_choose,
            portal_camera_open,
            portal_location_get,
        ])
        .run(tauri::generate_context!())
        .expect("error while running the sevn app");
}
