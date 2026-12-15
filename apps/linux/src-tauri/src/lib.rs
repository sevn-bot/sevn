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

use std::panic::AssertUnwindSafe;
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Mutex;

use base64::engine::general_purpose::URL_SAFE_NO_PAD;
use base64::Engine;
use tauri::{AppHandle, Emitter, Manager, Runtime, State, WindowEvent};
use tauri_plugin_window_state::StateFlags;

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

/// The action of a full argv (`argv[0]` first): `--toggle` toggles the window, `--hidden`
/// starts in the tray, anything else focuses it.
pub fn launch_action(args: &[String]) -> LaunchAction {
    let flags = || args.iter().skip(1).map(String::as_str);
    if flags().any(|flag| flag == "--toggle") {
        LaunchAction::Toggle
    } else if flags().any(|flag| flag == "--hidden") {
        LaunchAction::Hidden
    } else {
        LaunchAction::Focus
    }
}

const MAIN: &str = "main";

fn show_main<R: Runtime>(app: &AppHandle<R>) {
    if let Some(window) = app.get_webview_window(MAIN) {
        let _ = window.unminimize();
        let _ = window.show();
        let _ = window.set_focus();
    }
}

fn toggle_main<R: Runtime>(app: &AppHandle<R>) {
    if let Some(window) = app.get_webview_window(MAIN) {
        if window.is_visible().unwrap_or(false) {
            let _ = window.hide();
        } else {
            show_main(app);
        }
    }
}

fn apply_launch<R: Runtime>(app: &AppHandle<R>, action: LaunchAction) {
    match action {
        LaunchAction::Focus => show_main(app),
        LaunchAction::Toggle => toggle_main(app),
        LaunchAction::Hidden => {}
    }
}

/// The native parts' shared state (plan 0072 D5).
struct Native {
    /// Set from the tray menu: `notify` shows nothing while paused.
    paused: AtomicBool,
    /// `None` when no StatusNotifier host runs (the tray is skipped).
    tray: Mutex<Option<tray::Tray<tauri::Wry>>>,
    /// The hotkey mode that actually took effect, settled once at start.
    hotkey: tokio::sync::OnceCell<hotkey::HotkeyMode>,
    autostart: autostart::Autostart,
}

impl Native {
    fn new() -> Self {
        Self {
            paused: AtomicBool::new(false),
            tray: Mutex::new(None),
            hotkey: tokio::sync::OnceCell::new(),
            autostart: autostart::Autostart::new(config_home(), launcher()),
        }
    }
}

/// `$XDG_CONFIG_HOME`, or `~/.config`.
fn config_home() -> PathBuf {
    std::env::var_os("XDG_CONFIG_HOME")
        .map(PathBuf::from)
        .filter(|path| path.is_absolute())
        .or_else(|| std::env::var_os("HOME").map(|home| PathBuf::from(home).join(".config")))
        .unwrap_or_else(|| PathBuf::from(".config"))
}

/// What autostart launches: the AppImage itself when running from one, else this binary.
fn launcher() -> PathBuf {
    std::env::var_os("APPIMAGE")
        .map(PathBuf::from)
        .or_else(|| std::env::current_exe().ok())
        .unwrap_or_else(|| PathBuf::from("sevn-app"))
}

/// Binds the hotkey the session allows and returns the mode that took effect.
async fn settle_hotkey(app: AppHandle) -> hotkey::HotkeyMode {
    let env = hotkey::detect_env().await;
    match hotkey::choose_mode(&env) {
        hotkey::HotkeyMode::Portal => {
            let handle = app.clone();
            match hotkey::bind_portal(move || toggle_main(&handle)).await {
                Ok(()) => hotkey::HotkeyMode::Portal,
                Err(error) => {
                    tracing::warn!(%error, "GlobalShortcuts portal refused the hotkey");
                    hotkey::HotkeyMode::fallback()
                }
            }
        }
        hotkey::HotkeyMode::X11 => {
            use tauri_plugin_global_shortcut::{GlobalShortcutExt, ShortcutState};
            let bound = app.global_shortcut().on_shortcut(
                hotkey::DEFAULT_ACCELERATOR,
                |app, _shortcut, event| {
                    if event.state == ShortcutState::Pressed {
                        toggle_main(app);
                    }
                },
            );
            match bound {
                Ok(()) => hotkey::HotkeyMode::X11,
                Err(error) => {
                    tracing::warn!(%error, "X11 refused the hotkey grab");
                    hotkey::HotkeyMode::fallback()
                }
            }
        }
        fallback => {
            tracing::info!("no global shortcut service; Settings shows the manual bind");
            fallback
        }
    }
}

/// Starts the tray when a StatusNotifier host would show it; otherwise logs once and skips.
fn start_tray(app: &AppHandle) {
    let present = tauri::async_runtime::block_on(async {
        match zbus::Connection::session().await {
            Ok(conn) => tray::host_present(&conn).await,
            Err(_) => false,
        }
    });
    if !present {
        tracing::info!("no StatusNotifier host on the session bus; the tray is skipped");
        return;
    }
    // libappindicator panics when the library is missing; that only costs the tray.
    let built = std::panic::catch_unwind(AssertUnwindSafe(|| tray::Tray::build(app)));
    match built {
        Ok(Ok(icon)) => {
            if let Ok(mut slot) = app.state::<Native>().tray.lock() {
                *slot = Some(icon);
            }
        }
        Ok(Err(error)) => tracing::warn!(%error, "the tray icon could not be built"),
        Err(_) => tracing::warn!("no AppIndicator library; the tray is skipped"),
    }
}

fn on_menu(app: &AppHandle, id: &str) {
    match id {
        tray::MENU_OPEN => show_main(app),
        tray::MENU_PAUSE => {
            let native = app.state::<Native>();
            let paused = native
                .tray
                .lock()
                .ok()
                .and_then(|slot| slot.as_ref().and_then(|tray| tray.pause.is_checked().ok()))
                .unwrap_or(!native.paused.load(Ordering::Relaxed));
            native.paused.store(paused, Ordering::Relaxed);
        }
        tray::MENU_QUIT => app.exit(0),
        _ => {}
    }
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
    app: AppHandle,
    native: State<'_, Native>,
    title: String,
    body: String,
    actions: Vec<notify::NotifyAction>,
    tag: String,
) -> AppResult<()> {
    let request = notify::NotifyRequest {
        title,
        body,
        actions,
        tag,
    };
    notify::validate(&request)?;
    if native.paused.load(Ordering::Relaxed) {
        return Ok(());
    }
    notify::show(request, move |event| {
        if event.action == "open" {
            show_main(&app);
        }
        if let Err(error) = app.emit_to(MAIN, notify::NOTIFY_ACTION_EVENT, event) {
            tracing::warn!(%error, "could not deliver a notification action");
        }
    })
    .await
}

#[tauri::command(rename_all = "snake_case")]
async fn tray_set(
    native: State<'_, Native>,
    status: tray::TrayStatus,
    waiting: u32,
) -> AppResult<()> {
    let slot = native
        .tray
        .lock()
        .map_err(|_| AppError::new(ErrorCode::Internal, "the tray state is unusable"))?;
    match slot.as_ref() {
        Some(icon) => icon
            .set(status, waiting)
            .map_err(|error| AppError::new(ErrorCode::Internal, format!("tray: {error}"))),
        // No StatusNotifier host: nothing shows a tray, and that is not an error.
        None => Ok(()),
    }
}

#[tauri::command(rename_all = "snake_case")]
async fn autostart_get(native: State<'_, Native>) -> AppResult<bool> {
    native.autostart.get()
}

#[tauri::command(rename_all = "snake_case")]
async fn autostart_set(native: State<'_, Native>, enabled: bool) -> AppResult<()> {
    native.autostart.set(enabled)
}

#[tauri::command(rename_all = "snake_case")]
async fn hotkey_status(
    app: AppHandle,
    native: State<'_, Native>,
) -> AppResult<hotkey::HotkeyStatus> {
    let mode = native
        .hotkey
        .get_or_init(|| settle_hotkey(app))
        .await
        .clone();
    Ok(hotkey::HotkeyStatus::new(mode, hotkey::on_hyprland()))
}

/// The desktop portals, reached on the first portal command and shared after (running
/// screencasts live here). A failed connect is not cached.
#[derive(Default)]
struct Desktop(tokio::sync::OnceCell<portals::Portals>);

impl Desktop {
    async fn get(&self) -> AppResult<&portals::Portals> {
        self.0.get_or_try_init(portals::Portals::session).await
    }
}

#[tauri::command(rename_all = "snake_case")]
async fn portal_status(desktop: State<'_, Desktop>) -> AppResult<portals::PortalStatus> {
    Ok(desktop.get().await?.status().await)
}

#[tauri::command(rename_all = "snake_case")]
async fn portal_screenshot(desktop: State<'_, Desktop>) -> AppResult<String> {
    desktop.get().await?.screenshot().await
}

#[tauri::command(rename_all = "snake_case")]
async fn portal_screencast_start(
    desktop: State<'_, Desktop>,
    types: Vec<portals::SourceType>,
    persist: bool,
) -> AppResult<portals::ScreencastSession> {
    desktop.get().await?.screencast_start(types, persist).await
}

#[tauri::command(rename_all = "snake_case")]
async fn portal_screencast_stop(desktop: State<'_, Desktop>, session_id: String) -> AppResult<()> {
    desktop.get().await?.screencast_stop(&session_id).await
}

#[tauri::command(rename_all = "snake_case")]
async fn portal_file_choose(
    desktop: State<'_, Desktop>,
    multiple: bool,
    filters: Vec<portals::FileFilter>,
) -> AppResult<Vec<String>> {
    desktop.get().await?.file_choose(multiple, filters).await
}

#[tauri::command(rename_all = "snake_case")]
async fn portal_camera_open(desktop: State<'_, Desktop>) -> AppResult<u32> {
    desktop.get().await?.camera_open().await
}

#[tauri::command(rename_all = "snake_case")]
async fn portal_location_get(
    desktop: State<'_, Desktop>,
    accuracy: portals::Accuracy,
) -> AppResult<portals::Location> {
    desktop.get().await?.location_get(accuracy).await
}

/// Builds and runs the app: one instance, the window state remembered, a tray when the
/// desktop has one (closing the window then hides it), and the global hotkey.
pub fn run() {
    let _ = tracing_subscriber::fmt()
        .json()
        .with_writer(std::io::stderr)
        .try_init();
    let first = launch_action(&std::env::args().collect::<Vec<_>>());
    tauri::Builder::default()
        // First, so a second launch hands its argv over before anything else starts.
        .plugin(tauri_plugin_single_instance::init(|app, argv, _cwd| {
            apply_launch(app, launch_action(&argv));
        }))
        .plugin(
            tauri_plugin_window_state::Builder::default()
                .with_state_flags(StateFlags::all() & !StateFlags::VISIBLE)
                .build(),
        )
        .plugin(tauri_plugin_global_shortcut::Builder::new().build())
        .manage(Store::default())
        .manage(Desktop::default())
        .manage(Native::new())
        .setup(move |app| {
            let handle = app.handle().clone();
            start_tray(&handle);
            let settle = handle.clone();
            tauri::async_runtime::spawn(async move {
                let native = settle.state::<Native>();
                native
                    .hotkey
                    .get_or_init(|| settle_hotkey(settle.clone()))
                    .await;
            });
            if first != LaunchAction::Hidden {
                show_main(&handle);
            }
            Ok(())
        })
        .on_menu_event(|app, event| on_menu(app, event.id().as_ref()))
        .on_window_event(|window, event| {
            if let WindowEvent::CloseRequested { api, .. } = event {
                let has_tray = window
                    .app_handle()
                    .state::<Native>()
                    .tray
                    .lock()
                    .is_ok_and(|slot| slot.is_some());
                if has_tray {
                    api.prevent_close();
                    let _ = window.hide();
                }
            }
        })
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
