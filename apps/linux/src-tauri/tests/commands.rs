//! Plan 0072 D1, D3, D4 and global convention 12, W1.1: the webview reaches native code only
//! through the D3 commands, and none of them hands it a private key.
//!
//! `EXPOSED_COMMANDS` (lib.rs), the `COMMANDS` list in build.rs (which generates the
//! `allow-<command>` permissions), the handlers registered in `run()`, and the permissions in
//! `capabilities/default.json` must be the same set. The capability may add only the two
//! `core:event` listen permissions (the `sevn://notify-action` event); no shell, fs, http or
//! other plugin permission.

mod support;

use std::collections::BTreeSet;
use std::path::PathBuf;

use sevn_app::error::{AppError, ErrorCode};
use sevn_app::secret::{ItemKind, SecretStore};
use sevn_app::EXPOSED_COMMANDS;
use sevn_app::{keys, profiles};
use support::secret_service::STORE_LOCK;
use support::vectors::{b64u, unb64u};
use support::{ids, ok};

const D3_COMMANDS: [&str; 18] = [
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

const EVENT_PERMISSIONS: [&str; 2] = ["core:event:allow-listen", "core:event:allow-unlisten"];

fn crate_file(relative: &str) -> String {
    let path = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join(relative);
    std::fs::read_to_string(&path)
        .unwrap_or_else(|error| panic!("read {}: {error}", path.display()))
}

fn json_file(relative: &str) -> serde_json::Value {
    serde_json::from_str(&crate_file(relative))
        .unwrap_or_else(|error| panic!("parse {relative}: {error}"))
}

/// The quoted names between `start` and the next `end` in a Rust source file.
fn quoted_list(source: &str, start: &str, end: &str) -> Vec<String> {
    let from = source
        .find(start)
        .unwrap_or_else(|| panic!("no {start:?} in the source"));
    let rest = &source[from + start.len()..];
    let body = &rest[..rest
        .find(end)
        .unwrap_or_else(|| panic!("no {end:?} after {start:?}"))];
    body.split('"')
        .skip(1)
        .step_by(2)
        .map(str::to_owned)
        .collect()
}

/// The identifiers inside `tauri::generate_handler![ … ]` in lib.rs.
fn registered_handlers() -> Vec<String> {
    let source = crate_file("src/lib.rs");
    let start = "generate_handler![";
    let from = source
        .find(start)
        .expect("run() registers handlers with generate_handler!");
    let rest = &source[from + start.len()..];
    let body = &rest[..rest.find(']').expect("generate_handler! closes")];
    body.split(',')
        .map(str::trim)
        .filter(|name| !name.is_empty())
        .map(|path| path.rsplit("::").next().unwrap_or(path).to_owned())
        .collect()
}

fn set<I: IntoIterator<Item = S>, S: Into<String>>(items: I) -> BTreeSet<String> {
    items.into_iter().map(Into::into).collect()
}

#[test]
fn exposed_commands_are_exactly_the_d3_list() {
    assert_eq!(EXPOSED_COMMANDS, D3_COMMANDS.as_slice());
    assert_eq!(
        set(EXPOSED_COMMANDS.iter().copied()).len(),
        EXPOSED_COMMANDS.len(),
        "no duplicates"
    );
}

#[test]
fn build_script_handlers_and_capability_agree_with_exposed_commands() {
    let exposed = set(EXPOSED_COMMANDS.iter().copied());
    let build = quoted_list(
        &crate_file("build.rs"),
        "const COMMANDS: &[&str] = &[",
        "];",
    );
    assert_eq!(set(build), exposed, "build.rs COMMANDS");
    assert_eq!(
        set(registered_handlers()),
        exposed,
        "generate_handler! in run()"
    );

    let capability = json_file("capabilities/default.json");
    let permissions: Vec<String> = capability["permissions"]
        .as_array()
        .expect("permissions is an array of strings")
        .iter()
        .map(|permission| permission.as_str().expect("string permission").to_owned())
        .collect();
    let mut expected: BTreeSet<String> = exposed
        .iter()
        .map(|command| format!("allow-{}", command.replace('_', "-")))
        .collect();
    expected.extend(
        EVENT_PERMISSIONS
            .iter()
            .map(|permission| (*permission).to_owned()),
    );
    assert_eq!(
        set(permissions.clone()),
        expected,
        "capabilities/default.json permissions"
    );
    assert_eq!(
        permissions.len(),
        expected.len(),
        "no duplicate permissions"
    );
    assert_eq!(
        capability["windows"],
        serde_json::json!(["main"]),
        "only the main window"
    );
}

#[test]
fn capability_grants_no_plugin_permissions() {
    let capability = json_file("capabilities/default.json");
    for permission in capability["permissions"].as_array().expect("permissions") {
        let permission = permission.as_str().expect("string permission");
        let plugin = permission.split(':').next().unwrap_or_default();
        if permission.contains(':') {
            assert!(
                EVENT_PERMISSIONS.contains(&permission),
                "{permission}: no plugin permission besides event listen ({plugin})"
            );
        }
        for banned in [
            "shell",
            "fs",
            "http",
            "process",
            "opener",
            "dialog",
            "clipboard",
            "updater",
        ] {
            assert!(
                !permission.starts_with(&format!("{banned}:")),
                "{permission} grants {banned}"
            );
        }
    }
}

#[test]
fn no_exposed_command_can_export_a_key() {
    for command in EXPOSED_COMMANDS {
        for word in ["export", "private", "seed", "secret", "raw"] {
            assert!(
                !command.contains(word),
                "{command} must not exist (convention 12)"
            );
        }
    }
}

#[test]
fn tauri_conf_pins_app_id_frontend_and_csp() {
    let conf = json_file("tauri.conf.json");
    assert_eq!(conf["identifier"], "bot.sevn.app", "D1 app id");
    assert_eq!(
        conf["build"]["frontendDist"], "../../../web/dist",
        "D1 loads the web build"
    );
    assert_eq!(
        conf["app"]["withGlobalTauri"], false,
        "no global Tauri object for page scripts"
    );
    let windows = conf["app"]["windows"].as_array().expect("windows");
    assert_eq!(windows.len(), 1, "one main window");
    assert_eq!(windows[0]["label"], "main");

    let csp = conf["app"]["security"]["csp"]
        .as_str()
        .expect("a CSP string (D4)");
    let connect: Vec<&str> = csp
        .split(';')
        .map(str::trim)
        .find_map(|directive| directive.strip_prefix("connect-src "))
        .expect("a connect-src directive")
        .split_whitespace()
        .collect();
    for needed in ["ipc:", "wss:", "ws:"] {
        assert!(
            connect.contains(&needed),
            "connect-src needs {needed}: {csp}"
        );
    }
    for source in &connect {
        assert!(
            ["ipc:", "http://ipc.localhost", "wss:", "ws:"].contains(source),
            "connect-src {source} is wider than D4 allows: {csp}"
        );
    }
}

#[test]
fn error_codes_serialise_as_snake_case_strings() {
    let table = [
        (ErrorCode::KeyringLocked, "keyring_locked"),
        (ErrorCode::KeyringUnavailable, "keyring_unavailable"),
        (ErrorCode::NotFound, "not_found"),
        (ErrorCode::InvalidInput, "invalid_input"),
        (ErrorCode::Unavailable, "unavailable"),
        (ErrorCode::Cancelled, "cancelled"),
        (ErrorCode::Internal, "internal"),
        (ErrorCode::NotImplemented, "not_implemented"),
    ];
    for (code, text) in table {
        assert_eq!(
            serde_json::to_value(code).expect("serialise"),
            serde_json::json!(text)
        );
        let back: ErrorCode = serde_json::from_value(serde_json::json!(text)).expect("deserialise");
        assert_eq!(back, code);
    }
}

#[test]
fn command_errors_cross_ipc_as_code_and_message() {
    let error = AppError::new(
        ErrorCode::KeyringLocked,
        "unlock the login keyring to continue",
    );
    assert_eq!(
        serde_json::to_value(&error).expect("serialise"),
        serde_json::json!({"code": "keyring_locked", "message": "unlock the login keyring to continue"})
    );
    let pending = AppError::not_implemented();
    assert_eq!(pending.code, ErrorCode::NotImplemented);
    assert_eq!(
        serde_json::to_value(&pending).expect("serialise")["code"],
        serde_json::json!("not_implemented")
    );
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "green after W2"]
async fn private_key_never_returned() {
    let _shared = STORE_LOCK.read().await;
    let store = ok(SecretStore::connect().await, "SecretStore::connect");
    let (key_id, host_id) = (ids::key_id(), ids::host_id());
    let message = b"sevn-v1|auth|ws|never-returned";

    let pubkey = keys::create(&store, &key_id).await;
    let signature = keys::sign(&store, &key_id, message).await;
    let put = profiles::put(&store, ids::profile(&host_id, &key_id)).await;
    let listed = profiles::list(&store).await;
    let seed = store.get(ItemKind::DeviceKey, &key_id).await;
    let _ = profiles::delete(&store, &host_id).await;
    let _ = keys::delete(&store, &key_id).await;

    let pubkey = ok(pubkey, "keys_create");
    let signature = ok(signature, "keys_sign");
    ok(put, "profiles_put");
    let listed = serde_json::to_string(&ok(listed, "profiles_list")).expect("serialise the list");
    let seed = ok(seed, "read the seed").expect("the seed is in the Secret Service");
    assert_eq!(seed.len(), 32);

    let forms = [
        b64u(&seed),
        base64::Engine::encode(&base64::engine::general_purpose::STANDARD, &seed),
        hex::encode(&seed),
        hex::encode_upper(&seed),
    ];
    for (what, returned) in [
        ("keys_create", &pubkey),
        ("keys_sign", &signature),
        ("profiles_list", &listed),
    ] {
        for form in &forms {
            assert!(
                !returned.contains(form.as_str()),
                "{what} returned the seed ({form})"
            );
        }
    }
    assert_eq!(
        unb64u(&pubkey).len(),
        32,
        "keys_create returns only the 32-byte public key"
    );
    assert_ne!(unb64u(&pubkey), seed);
    assert_eq!(
        unb64u(&signature).len(),
        64,
        "keys_sign returns only the 64-byte signature"
    );
}
