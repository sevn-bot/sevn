//! Plan 0072 D1 and D5, W1.3: notifications, tray, hotkey, autostart, single-instance launch.
//!
//! Pinned: `notify::validate` (InvalidInput for an empty title, more than 3 actions, or an action
//! id other than open/approve/deny), `NOTIFY_ACTION_EVENT = "sevn://notify-action"`;
//! `tray::status_for` / `tooltip` / `host_present`; `hotkey::choose_mode` (wayland+portal →
//! Portal, !wayland && x11 → X11, else Fallback with the Hyprland, Omarchy and GNOME texts);
//! `Autostart` (XDG `<config_home>/autostart/sevn-app.desktop` with `Exec=<exec> --hidden`, off by
//! default); `launch_action` (`--toggle` → Toggle, `--hidden` → Hidden, else Focus).

mod support;

use std::path::PathBuf;

use sevn_app::autostart::Autostart;
use sevn_app::error::ErrorCode;
use sevn_app::hotkey::{self, HotkeyEnv, HotkeyMode};
use sevn_app::notify::{self, NotifyAction, NotifyActionEvent, NotifyRequest};
use sevn_app::tray::{self, TrayStatus};
use sevn_app::{launch_action, LaunchAction};
use support::ok;
use support::watcher::{tray_bus, FakeWatcher};

fn action(id: &str, label: &str) -> NotifyAction {
    NotifyAction {
        id: id.to_owned(),
        label: label.to_owned(),
    }
}

fn request(title: &str, actions: Vec<NotifyAction>) -> NotifyRequest {
    NotifyRequest {
        title: title.to_owned(),
        body: "Bot wants to run `rm -rf build/` on Mac mini".to_owned(),
        actions,
        tag: "pending:host_abc:pnd_1".to_owned(),
    }
}

// ---- notifications ------------------------------------------------------------------------

#[test]
fn notify_action_event_name_and_payload_shape() {
    assert_eq!(notify::NOTIFY_ACTION_EVENT, "sevn://notify-action");
    let event = NotifyActionEvent {
        tag: "pending:host_abc:pnd_1".to_owned(),
        action: "approve".to_owned(),
    };
    assert_eq!(
        serde_json::to_value(&event).expect("serialise"),
        serde_json::json!({"tag": "pending:host_abc:pnd_1", "action": "approve"}),
        "the payload web/src/app/notify.ts handleNoticeAction receives"
    );
}

#[test]
#[ignore = "green after W3"]
fn notify_validate_accepts_documented_requests() {
    let cases = [
        ("no actions", request("Turn failed", vec![])),
        (
            "open only",
            request("Question from Bot", vec![action("open", "Open")]),
        ),
        (
            "approval",
            request(
                "Approval needed",
                vec![
                    action("open", "Open"),
                    action("approve", "Approve"),
                    action("deny", "Deny"),
                ],
            ),
        ),
        (
            "unicode title",
            request("Freigabe nötig — Küche 🏠", vec![action("open", "Öffnen")]),
        ),
    ];
    for (name, req) in cases {
        ok(notify::validate(&req), name);
    }
}

#[test]
#[ignore = "green after W3"]
fn notify_validate_rejects_bad_requests() {
    let four = vec![
        action("open", "Open"),
        action("approve", "Approve"),
        action("deny", "Deny"),
        action("open", "Open again"),
    ];
    let cases = [
        ("empty title", request("", vec![action("open", "Open")])),
        ("more than three actions", request("Approval needed", four)),
        (
            "unknown action id",
            request("Approval needed", vec![action("delete", "Delete")]),
        ),
        (
            "action id case",
            request("Approval needed", vec![action("Approve", "Approve")]),
        ),
        (
            "empty action id",
            request("Approval needed", vec![action("", "Nothing")]),
        ),
    ];
    for (name, req) in cases {
        match notify::validate(&req) {
            Err(error) => {
                assert_eq!(error.code, ErrorCode::InvalidInput, "{name}: {error:?}");
                assert!(!error.message.is_empty(), "{name}: say what is wrong");
            }
            Ok(()) => panic!("{name}: must be refused"),
        }
    }
}

// ---- tray ---------------------------------------------------------------------------------

#[test]
fn tray_status_crosses_ipc_as_all_some_none() {
    for (status, text) in [
        (TrayStatus::All, "all"),
        (TrayStatus::Some, "some"),
        (TrayStatus::None, "none"),
    ] {
        assert_eq!(
            serde_json::to_value(status).expect("serialise"),
            serde_json::json!(text)
        );
        let back: TrayStatus =
            serde_json::from_value(serde_json::json!(text)).expect("deserialise");
        assert_eq!(back, status);
    }
}

#[test]
#[ignore = "green after W3"]
fn tray_status_maps_reachable_hosts() {
    let table = [
        (0, 0, TrayStatus::None),
        (0, 1, TrayStatus::None),
        (0, 3, TrayStatus::None),
        (1, 3, TrayStatus::Some),
        (2, 3, TrayStatus::Some),
        (3, 3, TrayStatus::All),
        (1, 1, TrayStatus::All),
        (200, 200, TrayStatus::All),
    ];
    for (reachable, total, expected) in table {
        assert_eq!(
            tray::status_for(reachable, total),
            expected,
            "{reachable} of {total} reachable"
        );
    }
}

#[test]
#[ignore = "green after W3"]
fn tray_tooltip_names_status_and_waiting_count() {
    assert_eq!(
        tray::tooltip(TrayStatus::All, 2),
        "sevn: all hosts reachable, 2 waiting",
        "the W0.4 example, verbatim"
    );
    let texts = [
        tray::tooltip(TrayStatus::All, 7),
        tray::tooltip(TrayStatus::Some, 7),
        tray::tooltip(TrayStatus::None, 7),
    ];
    for text in &texts {
        assert!(text.starts_with("sevn: "), "{text:?}");
        assert!(
            text.contains("7 waiting"),
            "{text:?} shows the waiting count"
        );
    }
    assert_ne!(texts[0], texts[1]);
    assert_ne!(texts[1], texts[2]);
    assert_ne!(texts[0], texts[2]);
    assert!(tray::tooltip(TrayStatus::None, 0).starts_with("sevn: "));
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "green after W3"]
async fn tray_host_absent_without_status_notifier_watcher() {
    let (_turn, conn) = tray_bus().await;
    assert!(
        !tray::host_present(&conn).await,
        "no org.kde.StatusNotifierWatcher on this bus"
    );
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "green after W3"]
async fn tray_host_present_with_a_registered_host() {
    let (_turn, conn) = tray_bus().await;
    let watcher = FakeWatcher::start(true)
        .await
        .expect("serve a fake StatusNotifierWatcher");
    let present = tray::host_present(&conn).await;
    watcher.stop().await;
    assert!(
        present,
        "a watcher with IsStatusNotifierHostRegistered=true is a tray host"
    );
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "green after W3"]
async fn tray_host_absent_when_the_watcher_has_no_host() {
    let (_turn, conn) = tray_bus().await;
    let watcher = FakeWatcher::start(false)
        .await
        .expect("serve a fake StatusNotifierWatcher");
    let present = tray::host_present(&conn).await;
    watcher.stop().await;
    assert!(
        !present,
        "IsStatusNotifierHostRegistered=false means nothing would show the icon"
    );
}

// ---- hotkey -------------------------------------------------------------------------------

#[test]
fn hotkey_constants_are_the_documented_texts() {
    assert_eq!(hotkey::DEFAULT_ACCELERATOR, "Super+Shift+S");
    assert_eq!(
        hotkey::HYPRLAND_BIND,
        "bind = SUPER SHIFT, S, exec, sevn-app --toggle"
    );
    assert_eq!(
        hotkey::OMARCHY_BIND,
        "hl.unbind(\"SUPER + SHIFT + S\")\no.bind(\"SUPER + SHIFT + S\", \"sevn\", \"sevn-app --toggle\")"
    );
    assert!(
        hotkey::GNOME_STEPS.contains("Custom Shortcuts"),
        "{}",
        hotkey::GNOME_STEPS
    );
    assert!(
        hotkey::GNOME_STEPS.contains("sevn-app --toggle"),
        "{}",
        hotkey::GNOME_STEPS
    );
}

#[test]
fn hotkey_mode_crosses_ipc_as_the_web_hotkey_status() {
    assert_eq!(
        serde_json::to_value(HotkeyMode::Portal).expect("ser"),
        serde_json::json!({"mode": "portal"})
    );
    assert_eq!(
        serde_json::to_value(HotkeyMode::X11).expect("ser"),
        serde_json::json!({"mode": "x11"})
    );
    let fallback = HotkeyMode::Fallback {
        hyprland: "h".to_owned(),
        omarchy: "o".to_owned(),
        gnome: "g".to_owned(),
    };
    assert_eq!(
        serde_json::to_value(fallback).expect("ser"),
        serde_json::json!({"mode": "fallback", "hyprland": "h", "omarchy": "o", "gnome": "g"})
    );
}

#[test]
#[ignore = "green after W3"]
fn hotkey_choose_mode_follows_the_session() {
    let fallback = HotkeyMode::Fallback {
        hyprland: hotkey::HYPRLAND_BIND.to_owned(),
        omarchy: hotkey::OMARCHY_BIND.to_owned(),
        gnome: hotkey::GNOME_STEPS.to_owned(),
    };
    let env = |wayland, global_shortcuts_portal, x11_display| HotkeyEnv {
        wayland,
        global_shortcuts_portal,
        x11_display,
    };
    let table = [
        (
            "wayland with the portal",
            env(true, true, false),
            HotkeyMode::Portal,
        ),
        (
            "wayland with the portal and Xwayland",
            env(true, true, true),
            HotkeyMode::Portal,
        ),
        ("plain X11", env(false, false, true), HotkeyMode::X11),
        ("X11 with a portal", env(false, true, true), HotkeyMode::X11),
        (
            "wayland without the portal (GNOME 46)",
            env(true, false, false),
            fallback.clone(),
        ),
        (
            "wayland without the portal, Xwayland only",
            env(true, false, true),
            fallback.clone(),
        ),
        (
            "no display at all",
            env(false, false, false),
            fallback.clone(),
        ),
        (
            "portal but no session type",
            env(false, true, false),
            fallback,
        ),
    ];
    for (name, session, expected) in table {
        assert_eq!(hotkey::choose_mode(&session), expected, "{name}");
    }
}

// ---- autostart ----------------------------------------------------------------------------

fn autostart(dir: &tempfile::TempDir) -> (Autostart, PathBuf, PathBuf) {
    let config_home = dir.path().join("config");
    let exec = PathBuf::from("/opt/sevn-app/sevn-app");
    (
        Autostart::new(config_home.clone(), exec.clone()),
        config_home,
        exec,
    )
}

#[test]
fn autostart_desktop_file_is_in_xdg_autostart() {
    let dir = tempfile::tempdir().expect("tempdir");
    let (autostart, config_home, _) = autostart(&dir);
    assert_eq!(
        autostart.desktop_file(),
        config_home.join("autostart").join("sevn-app.desktop")
    );
}

#[test]
#[ignore = "green after W3"]
fn autostart_is_off_by_default() {
    let dir = tempfile::tempdir().expect("tempdir");
    let (autostart, _, _) = autostart(&dir);
    assert!(
        !ok(autostart.get(), "autostart.get"),
        "off until the user turns it on"
    );
    assert!(!autostart.desktop_file().exists(), "get() writes nothing");
}

#[test]
#[ignore = "green after W3"]
fn autostart_set_true_writes_the_desktop_file() {
    let dir = tempfile::tempdir().expect("tempdir");
    let (autostart, _, exec) = autostart(&dir);
    ok(autostart.set(true), "autostart.set(true)");
    let text = std::fs::read_to_string(autostart.desktop_file()).expect("the .desktop file exists");
    let lines: Vec<&str> = text.lines().map(str::trim_end).collect();
    assert_eq!(lines.first().copied(), Some("[Desktop Entry]"), "{text}");
    assert!(lines.contains(&"Type=Application"), "{text}");
    assert!(lines.iter().any(|line| line.starts_with("Name=")), "{text}");
    assert!(
        lines.contains(&format!("Exec={} --hidden", exec.display()).as_str()),
        "starts hidden in the tray: {text}"
    );
    assert!(ok(autostart.get(), "autostart.get"));
    ok(autostart.set(true), "setting it on twice is fine");
    assert!(ok(autostart.get(), "still on"));
}

#[test]
#[ignore = "green after W3"]
fn autostart_set_false_removes_the_desktop_file() {
    let dir = tempfile::tempdir().expect("tempdir");
    let (autostart, _, _) = autostart(&dir);
    ok(autostart.set(true), "turn on");
    assert!(autostart.desktop_file().exists());
    ok(autostart.set(false), "turn off");
    assert!(
        !autostart.desktop_file().exists(),
        "the entry is removed, not just disabled"
    );
    assert!(!ok(autostart.get(), "get after off"));
    ok(autostart.set(false), "turning it off again is fine");
}

#[test]
#[ignore = "green after W3"]
fn autostart_reports_an_unwritable_config_home() {
    let dir = tempfile::tempdir().expect("tempdir");
    let not_a_dir = dir.path().join("file");
    std::fs::write(&not_a_dir, b"").expect("write a plain file");
    let autostart = Autostart::new(not_a_dir, PathBuf::from("/usr/bin/sevn-app"));
    match autostart.set(true) {
        Err(error) => {
            assert_ne!(error.code, ErrorCode::NotImplemented, "{error:?}");
            assert!(!error.message.is_empty());
        }
        Ok(()) => panic!("a config home that is a file cannot hold autostart/"),
    }
}

// ---- single instance ----------------------------------------------------------------------

#[test]
#[ignore = "green after W3"]
fn launch_action_maps_the_cli_flags() {
    let args = |list: &[&str]| {
        list.iter()
            .map(|arg| (*arg).to_owned())
            .collect::<Vec<String>>()
    };
    let table = [
        (args(&["sevn-app"]), LaunchAction::Focus),
        (args(&["sevn-app", "--toggle"]), LaunchAction::Toggle),
        (args(&["sevn-app", "--hidden"]), LaunchAction::Hidden),
        (
            args(&["/usr/bin/sevn-app", "--toggle"]),
            LaunchAction::Toggle,
        ),
        (args(&["sevn-app", "--unknown"]), LaunchAction::Focus),
        (args(&["sevn-app", "toggle"]), LaunchAction::Focus),
        (args(&[]), LaunchAction::Focus),
    ];
    for (argv, expected) in table {
        assert_eq!(launch_action(&argv), expected, "{argv:?}");
    }
}
