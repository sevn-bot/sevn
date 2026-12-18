//! Plan 0072 WF, finding F4: one app id everywhere. The portal's host registry looks up
//! `<app id>.desktop`, so the packaged desktop file is `bot.sevn.app.desktop`, matching the Tauri
//! identifier and `hotkey::APP_ID`; `StartupWMClass=sevn-app` stays.

use std::path::{Path, PathBuf};

use sevn_app::hotkey;

const DESKTOP: &str = "bot.sevn.app.desktop";

fn linux() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .expect("apps/linux")
        .to_path_buf()
}

fn read(path: &Path) -> String {
    std::fs::read_to_string(path).unwrap_or_else(|e| panic!("{}: {e}", path.display()))
}

fn identifier() -> String {
    let conf: serde_json::Value =
        serde_json::from_str(&read(&linux().join("src-tauri/tauri.conf.json"))).expect("json");
    conf["identifier"].as_str().expect("identifier").to_owned()
}

#[test]
fn the_tauri_identifier_is_the_portal_app_id() {
    assert_eq!(identifier(), hotkey::APP_ID);
    assert_eq!(hotkey::APP_ID, "bot.sevn.app");
}

#[test]
#[ignore = "green after WF"]
fn the_packaged_desktop_file_is_named_after_the_app_id() {
    let mut desktops: Vec<String> = std::fs::read_dir(linux().join("packaging"))
        .expect("apps/linux/packaging")
        .filter_map(|entry| entry.ok()?.file_name().into_string().ok())
        .filter(|name| name.ends_with(".desktop"))
        .collect();
    desktops.sort();
    assert_eq!(desktops, vec![DESKTOP.to_owned()]);
    assert_eq!(DESKTOP, format!("{}.desktop", identifier()));
    let text = read(&linux().join("packaging").join(DESKTOP));
    let lines: Vec<&str> = text.lines().collect();
    for line in ["Exec=sevn-app", "StartupWMClass=sevn-app"] {
        assert!(
            lines.iter().any(|l| l.starts_with(line)),
            "{line} in {DESKTOP}"
        );
    }
}

#[test]
#[ignore = "green after WF"]
fn the_aur_package_installs_the_app_id_desktop_file() {
    let pkgbuild = read(&linux().join("packaging/aur/PKGBUILD"));
    assert!(
        pkgbuild.contains(&format!("/usr/share/applications/{DESKTOP}")),
        "PKGBUILD installs {DESKTOP}"
    );
    assert!(
        !pkgbuild.contains("applications/sevn-app.desktop"),
        "no second desktop file under the old name"
    );
    let source = pkgbuild
        .lines()
        .find(|l| l.starts_with("source="))
        .expect("source=");
    assert!(source.contains(DESKTOP), "{source}");
}

#[test]
#[ignore = "green after WF"]
fn the_release_ships_the_app_id_desktop_file() {
    let root = linux()
        .parent()
        .expect("apps")
        .parent()
        .expect("repo")
        .to_path_buf();
    let workflow = read(&root.join(".github/workflows/release-linux.yml"));
    assert!(
        workflow.contains(DESKTOP),
        "release-linux.yml ships {DESKTOP}"
    );
    assert!(
        !workflow.contains("sevn-app.desktop"),
        "release-linux.yml still names sevn-app.desktop"
    );
}
