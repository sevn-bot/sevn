//! Plan 0072 WF, finding F4: the global hotkey through the GlobalShortcuts portal, against a fake
//! portal on the session bus. The shortcut is named after the app id only when the portal's host
//! registry accepted `bot.sevn.app`; when it refuses, `bind_portal` fails so the app reports
//! `fallback` (no `global` bind line) instead of a shortcut the portal filed under another name.
//!
//! ashpd keeps one session connection per process, so every test runs on one runtime.

mod support;

use std::sync::LazyLock;

use sevn_app::hotkey;
use support::portal::{FakePortal, Iface, RESPONSE_SUCCESS};

static RUNTIME: LazyLock<tokio::runtime::Runtime> = LazyLock::new(|| {
    tokio::runtime::Builder::new_multi_thread()
        .enable_all()
        .build()
        .expect("a runtime")
});

async fn bind_with(registry: Iface) -> (Result<(), String>, Vec<String>, Vec<Option<String>>) {
    let portal = FakePortal::start(&[Iface::GlobalShortcuts, registry], RESPONSE_SUCCESS).await;
    let bound = tokio::time::timeout(
        std::time::Duration::from_secs(20),
        hotkey::bind_portal(|| {}),
    )
    .await
    .expect("bind_portal answers within 20 s");
    let methods = portal.methods();
    let registered = portal
        .calls_of("Registry.Register")
        .into_iter()
        .map(|call| call.path)
        .collect();
    portal.stop().await;
    (bound, methods, registered)
}

#[test]
fn the_shortcut_binds_once_the_registry_accepts_the_app_id() {
    RUNTIME.block_on(async {
        let (bound, methods, registered) = bind_with(Iface::RegistryAccepts).await;
        assert_eq!(bound, Ok(()), "{methods:?}");
        assert_eq!(registered, vec![Some(hotkey::APP_ID.to_owned())]);
        assert_eq!(
            methods,
            vec![
                "Registry.Register",
                "GlobalShortcuts.CreateSession",
                "GlobalShortcuts.BindShortcuts",
            ]
        );
    });
}

#[test]
#[ignore = "green after WF"]
fn a_refused_registration_is_not_a_bound_shortcut() {
    RUNTIME.block_on(async {
        let (bound, methods, registered) = bind_with(Iface::RegistryRefuses).await;
        assert_eq!(registered, vec![Some(hotkey::APP_ID.to_owned())]);
        let error = bound.expect_err("a refused registration fails the bind (mode fallback)");
        assert!(!error.is_empty());
        assert!(
            !methods.iter().any(|m| m == "GlobalShortcuts.BindShortcuts"),
            "nothing is bound under a name the portal did not register: {methods:?}"
        );
    });
}
