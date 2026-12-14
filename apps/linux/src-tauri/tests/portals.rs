//! Plan 0072 D6, W1.4: the XDG portal wrappers against a fake `org.freedesktop.portal.Desktop`
//! that the test serves on the session bus (see `support/portal.rs`), passed in through
//! `Portals::with_connection`.
//!
//! Pinned: a request answered with response 0 succeeds, response 1 (the user cancelled) is
//! `Cancelled`, an interface the backend does not serve is `Unavailable`, and `status()` reports
//! which of the six interfaces exist.

mod support;

use sevn_app::error::ErrorCode;
use sevn_app::portals::{Accuracy, FileFilter, PortalStatus, Portals, SourceType};
use support::portal::{
    FakePortal, Iface, ACCURACY_METRES, ALL, CHOSEN_FILES, LATITUDE, LONGITUDE, RESPONSE_CANCELLED,
    RESPONSE_SUCCESS, SCREENCAST_NODE, SCREENSHOT_URI,
};
use support::{expect_code, ok};

use std::collections::HashMap;

use futures_util::StreamExt as _;
use support::portal::{DESKTOP_PATH, PORTAL_NAME, REQUEST_IFACE};
use zbus::{Connection, MessageStream, OwnedObjectPath, OwnedVariant, Variant};

async fn portals(fake: &FakePortal) -> Portals {
    ok(
        Portals::with_connection(fake.client().await).await,
        "Portals::with_connection",
    )
}

async fn with_portal<T, F, Fut>(ifaces: &[Iface], response: u32, run: F) -> (T, FakePortal)
where
    F: FnOnce(Portals) -> Fut,
    Fut: std::future::Future<Output = T>,
{
    let fake = FakePortal::start(ifaces, response).await;
    let portals = portals(&fake).await;
    let out = tokio::time::timeout(std::time::Duration::from_secs(20), run(portals))
        .await
        .expect("the portal call finished (no hang waiting for a Response)");
    (out, fake)
}

// ---- the fake itself (unmarked: proves the harness, so a RED failure is the product's) ------

/// Calls a request method on the fake with a known `handle_token` and returns the predicted
/// handle together with the `Response` it emits.
async fn raw_request(
    client: &Connection,
    iface: &str,
    method: &str,
    body: &(impl serde::Serialize + zbus::DynamicType),
) -> (OwnedObjectPath, u32, HashMap<String, OwnedVariant>) {
    let mut stream = MessageStream::from(client);
    let reply = client
        .call_method(Some(PORTAL_NAME), DESKTOP_PATH, Some(iface), method, body)
        .await
        .expect("the fake answers the request");
    let handle: OwnedObjectPath = reply.body().deserialize().expect("a request handle");
    let response = tokio::time::timeout(std::time::Duration::from_secs(5), async {
        while let Some(message) = stream.next().await {
            let message = message.expect("a message");
            let header = message.header();
            if header
                .member()
                .is_some_and(|member| member.as_str() == "Response")
                && header
                    .interface()
                    .is_some_and(|name| name.as_str() == REQUEST_IFACE)
                && header
                    .path()
                    .is_some_and(|path| path.as_str() == handle.as_str())
            {
                return message
                    .body()
                    .deserialize::<(u32, HashMap<String, OwnedVariant>)>()
                    .expect("Response(u, a{sv})");
            }
        }
        panic!("the stream ended without a Response");
    })
    .await
    .expect("a Response within 5 s");
    (handle, response.0, response.1)
}

fn options(token: &str) -> HashMap<&str, Variant<'_>> {
    HashMap::from([("handle_token", Variant::from(token))])
}

#[tokio::test(flavor = "multi_thread")]
async fn fake_portal_answers_on_the_predicted_request_handle() {
    let fake = FakePortal::start(&[Iface::Screenshot], RESPONSE_SUCCESS).await;
    let client = fake.client().await;
    let (handle, code, results) = raw_request(
        &client,
        "org.freedesktop.portal.Screenshot",
        "Screenshot",
        &("", options("sevn_t1")),
    )
    .await;
    let sender = client
        .unique_name()
        .expect("a unique name")
        .as_str()
        .trim_start_matches(':')
        .replace('.', "_");
    let missing = client
        .call_method(
            Some(PORTAL_NAME),
            DESKTOP_PATH,
            Some("org.freedesktop.portal.FileChooser"),
            "OpenFile",
            &("", "t", options("sevn_t2")),
        )
        .await;
    let calls = fake.methods();
    fake.stop().await;
    assert_eq!(
        handle.as_str(),
        format!("{DESKTOP_PATH}/request/{sender}/sevn_t1")
    );
    assert_eq!(code, RESPONSE_SUCCESS);
    let uri =
        String::try_from(results.get("uri").expect("a uri result").clone()).expect("a string uri");
    assert_eq!(uri, SCREENSHOT_URI);
    assert!(
        missing.is_err(),
        "an interface the fake does not serve fails on the bus"
    );
    assert_eq!(calls, vec!["Screenshot.Screenshot"]);
}

#[tokio::test(flavor = "multi_thread")]
async fn fake_portal_reports_cancel_and_screencast_streams() {
    let cancelled = FakePortal::start(&[Iface::Screenshot], RESPONSE_CANCELLED).await;
    let client = cancelled.client().await;
    let (_, code, _) = raw_request(
        &client,
        "org.freedesktop.portal.Screenshot",
        "Screenshot",
        &("", options("sevn_t3")),
    )
    .await;
    cancelled.stop().await;
    assert_eq!(code, RESPONSE_CANCELLED);

    let fake = FakePortal::start(&[Iface::ScreenCast], RESPONSE_SUCCESS).await;
    let client = fake.client().await;
    let session_options = HashMap::from([
        ("handle_token", Variant::from("sevn_t4")),
        ("session_handle_token", Variant::from("sevn_s1")),
    ]);
    let (_, created, results) = raw_request(
        &client,
        "org.freedesktop.portal.ScreenCast",
        "CreateSession",
        &(session_options,),
    )
    .await;
    let session = String::try_from(
        results
            .get("session_handle")
            .expect("session_handle")
            .clone(),
    )
    .expect("a string");
    let session = OwnedObjectPath::try_from(session).expect("an object path");
    let (_, started, results) = raw_request(
        &client,
        "org.freedesktop.portal.ScreenCast",
        "Start",
        &(&session, "", options("sevn_t5")),
    )
    .await;
    let streams = <Vec<(u32, HashMap<String, OwnedVariant>)>>::try_from(
        results.get("streams").expect("streams").clone(),
    )
    .expect("streams a(ua{sv})");
    let closed = client
        .call_method(
            Some(PORTAL_NAME),
            &session,
            Some("org.freedesktop.portal.Session"),
            "Close",
            &(),
        )
        .await;
    let closes = fake.calls_of("Session.Close");
    fake.stop().await;
    assert_eq!((created, started), (RESPONSE_SUCCESS, RESPONSE_SUCCESS));
    assert_eq!(streams.len(), 1);
    assert_eq!(streams[0].0, SCREENCAST_NODE);
    closed.expect("the session object answers Close");
    assert_eq!(closes.len(), 1);
    assert_eq!(closes[0].path.as_deref(), Some(session.as_str()));
}

// ---- status -------------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
#[ignore = "green after W4"]
async fn status_reflects_the_served_interfaces() {
    let (status, fake) = with_portal(
        &[Iface::Screenshot, Iface::FileChooser],
        RESPONSE_SUCCESS,
        |p| async move { p.status().await },
    )
    .await;
    fake.stop().await;
    assert_eq!(
        status,
        PortalStatus {
            screenshot: true,
            screencast: false,
            file_chooser: true,
            camera: false,
            location: false,
            global_shortcuts: false,
        }
    );
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "green after W4"]
async fn status_reports_every_interface_when_all_exist() {
    let (status, fake) =
        with_portal(&ALL, RESPONSE_SUCCESS, |p| async move { p.status().await }).await;
    fake.stop().await;
    assert_eq!(
        status,
        PortalStatus {
            screenshot: true,
            screencast: true,
            file_chooser: true,
            camera: true,
            location: true,
            global_shortcuts: true,
        }
    );
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "green after W4"]
async fn status_with_only_global_shortcuts() {
    let (status, fake) = with_portal(
        &[Iface::GlobalShortcuts],
        RESPONSE_SUCCESS,
        |p| async move { p.status().await },
    )
    .await;
    fake.stop().await;
    assert_eq!(
        status,
        PortalStatus {
            global_shortcuts: true,
            ..PortalStatus::default()
        }
    );
}

// ---- screenshot ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
#[ignore = "green after W4"]
async fn screenshot_returns_the_portal_uri() {
    let (uri, fake) = with_portal(
        &ALL,
        RESPONSE_SUCCESS,
        |p| async move { p.screenshot().await },
    )
    .await;
    let methods = fake.methods();
    fake.stop().await;
    assert_eq!(ok(uri, "screenshot"), SCREENSHOT_URI);
    assert_eq!(methods, vec!["Screenshot.Screenshot"]);
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "green after W4"]
async fn screenshot_cancelled_by_the_user() {
    let (uri, fake) = with_portal(
        &ALL,
        RESPONSE_CANCELLED,
        |p| async move { p.screenshot().await },
    )
    .await;
    fake.stop().await;
    expect_code(uri, ErrorCode::Cancelled);
}

// ---- screencast ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
#[ignore = "green after W4"]
async fn screencast_start_returns_the_session_and_pipewire_node() {
    let (session, fake) = with_portal(&ALL, RESPONSE_SUCCESS, |p| async move {
        p.screencast_start(vec![SourceType::Monitor, SourceType::Window], false)
            .await
    })
    .await;
    let select = fake.calls_of("ScreenCast.SelectSources");
    let start = fake.calls_of("ScreenCast.Start");
    let created = fake.calls_of("ScreenCast.CreateSession");
    fake.stop().await;

    let session = ok(session, "screencast_start");
    assert_eq!(
        session.node_id, SCREENCAST_NODE,
        "the PipeWire node from the Start response"
    );
    assert!(!session.session_id.is_empty());
    assert_eq!(created.len(), 1, "one CreateSession");
    assert_eq!(select.len(), 1, "one SelectSources");
    assert_eq!(start.len(), 1, "one Start");
    assert_eq!(select[0].types, Some(1 | 2), "MONITOR | WINDOW");
    assert!(
        matches!(select[0].persist_mode, None | Some(0)),
        "persist=false asks for no persistence: {:?}",
        select[0].persist_mode
    );
    assert_eq!(
        select[0].path, start[0].path,
        "SelectSources and Start use the same session"
    );
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "green after W4"]
async fn screencast_types_and_persist_reach_the_portal() {
    let (session, fake) = with_portal(&ALL, RESPONSE_SUCCESS, |p| async move {
        p.screencast_start(vec![SourceType::Window], true).await
    })
    .await;
    let select = fake.calls_of("ScreenCast.SelectSources");
    fake.stop().await;
    ok(session, "screencast_start");
    assert_eq!(select.len(), 1);
    assert_eq!(select[0].types, Some(2), "WINDOW only");
    assert!(
        matches!(select[0].persist_mode, Some(mode) if mode != 0),
        "persist=true asks the portal to persist: {:?}",
        select[0].persist_mode
    );
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "green after W4"]
async fn screencast_stop_closes_the_portal_session() {
    let (outcome, fake) = with_portal(&ALL, RESPONSE_SUCCESS, |p| async move {
        let session = p.screencast_start(vec![SourceType::Monitor], false).await?;
        let stopped = p.screencast_stop(&session.session_id).await;
        // Give the Close call time to land before reading the log.
        tokio::time::sleep(std::time::Duration::from_millis(200)).await;
        stopped
    })
    .await;
    let start = fake.calls_of("ScreenCast.Start");
    let closed = fake.calls_of("Session.Close");
    fake.stop().await;
    ok(outcome, "screencast_start then screencast_stop");
    assert_eq!(closed.len(), 1, "the portal session is closed: {closed:?}");
    assert_eq!(closed[0].path, start[0].path, "the session that Start used");
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "green after W4"]
async fn screencast_cancelled_by_the_user() {
    let (session, fake) = with_portal(&ALL, RESPONSE_CANCELLED, |p| async move {
        p.screencast_start(vec![SourceType::Monitor], false).await
    })
    .await;
    fake.stop().await;
    expect_code(session, ErrorCode::Cancelled);
}

// ---- file chooser -------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
#[ignore = "green after W4"]
async fn file_choose_passes_multiple_and_filters_and_returns_uris() {
    let filters = vec![
        FileFilter {
            name: "Images".to_owned(),
            patterns: vec!["*.png".to_owned(), "*.jpg".to_owned()],
        },
        FileFilter {
            name: "Bilder — alle".to_owned(),
            patterns: vec!["*".to_owned()],
        },
    ];
    let (uris, fake) = with_portal(&ALL, RESPONSE_SUCCESS, |p| async move {
        p.file_choose(true, filters).await
    })
    .await;
    let open = fake.calls_of("FileChooser.OpenFile");
    fake.stop().await;
    assert_eq!(
        ok(uris, "file_choose"),
        CHOSEN_FILES.to_vec(),
        "URIs as the portal returned them"
    );
    assert_eq!(open.len(), 1);
    assert_eq!(open[0].multiple, Some(true));
    assert_eq!(
        open[0].filters,
        Some(vec![
            (
                "Images".to_owned(),
                vec![(0, "*.png".to_owned()), (0, "*.jpg".to_owned())]
            ),
            ("Bilder — alle".to_owned(), vec![(0, "*".to_owned())]),
        ]),
        "each pattern is a glob (type 0)"
    );
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "green after W4"]
async fn file_choose_single_without_filters() {
    let (uris, fake) = with_portal(&ALL, RESPONSE_SUCCESS, |p| async move {
        p.file_choose(false, vec![]).await
    })
    .await;
    let open = fake.calls_of("FileChooser.OpenFile");
    fake.stop().await;
    assert_eq!(ok(uris, "file_choose"), vec![CHOSEN_FILES[0].to_owned()]);
    assert_eq!(open.len(), 1);
    assert!(
        matches!(open[0].multiple, None | Some(false)),
        "{:?}",
        open[0].multiple
    );
    assert!(
        open[0].filters.as_ref().is_none_or(Vec::is_empty),
        "no filters sent: {:?}",
        open[0].filters
    );
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "green after W4"]
async fn file_choose_cancelled_by_the_user() {
    let (uris, fake) = with_portal(&ALL, RESPONSE_CANCELLED, |p| async move {
        p.file_choose(true, vec![]).await
    })
    .await;
    fake.stop().await;
    expect_code(uris, ErrorCode::Cancelled);
}

// ---- camera -------------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
#[ignore = "green after W4"]
async fn camera_open_requests_access_then_the_pipewire_remote() {
    // The node id comes from PipeWire behind the remote fd, which this fake cannot serve, so
    // the result is not asserted here; the portal handshake is (WV checks a real camera).
    let (_node, fake) = with_portal(
        &ALL,
        RESPONSE_SUCCESS,
        |p| async move { p.camera_open().await },
    )
    .await;
    let methods = fake.methods();
    fake.stop().await;
    assert_eq!(
        methods,
        vec!["Camera.AccessCamera", "Camera.OpenPipeWireRemote"],
        "access is granted before the PipeWire remote is opened"
    );
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "green after W4"]
async fn camera_cancelled_by_the_user() {
    let (node, fake) = with_portal(&ALL, RESPONSE_CANCELLED, |p| async move {
        p.camera_open().await
    })
    .await;
    let methods = fake.methods();
    fake.stop().await;
    expect_code(node, ErrorCode::Cancelled);
    assert!(
        !methods
            .iter()
            .any(|method| method == "Camera.OpenPipeWireRemote"),
        "no PipeWire remote without access: {methods:?}"
    );
}

// ---- location -----------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
#[ignore = "green after W4"]
async fn location_get_returns_the_portal_fix() {
    let (fix, fake) = with_portal(&ALL, RESPONSE_SUCCESS, |p| async move {
        p.location_get(Accuracy::Exact).await
    })
    .await;
    let created = fake.calls_of("Location.CreateSession");
    fake.stop().await;
    let fix = ok(fix, "location_get");
    assert!((fix.latitude - LATITUDE).abs() < 1e-9, "{fix:?}");
    assert!((fix.longitude - LONGITUDE).abs() < 1e-9, "{fix:?}");
    assert!(
        (fix.accuracy - ACCURACY_METRES).abs() < 1e-9,
        "accuracy in metres: {fix:?}"
    );
    assert_eq!(created.len(), 1);
    assert_eq!(
        created[0].accuracy,
        Some(5),
        "Exact is the portal's EXACT (5)"
    );
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "green after W4"]
async fn location_coarse_asks_for_less_than_exact() {
    let (fix, fake) = with_portal(&ALL, RESPONSE_SUCCESS, |p| async move {
        p.location_get(Accuracy::Coarse).await
    })
    .await;
    let created = fake.calls_of("Location.CreateSession");
    fake.stop().await;
    ok(fix, "location_get");
    assert_eq!(created.len(), 1);
    assert!(
        matches!(created[0].accuracy, Some(1..=4)),
        "Coarse maps to COUNTRY..STREET, never NONE or EXACT: {:?}",
        created[0].accuracy
    );
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "green after W4"]
async fn location_cancelled_by_the_user() {
    let (fix, fake) = with_portal(&ALL, RESPONSE_CANCELLED, |p| async move {
        p.location_get(Accuracy::Exact).await
    })
    .await;
    fake.stop().await;
    expect_code(fix, ErrorCode::Cancelled);
}

// ---- missing interfaces -------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
#[ignore = "green after W4"]
async fn missing_interfaces_are_unavailable() {
    let (results, fake) = with_portal(&[Iface::Screenshot], RESPONSE_SUCCESS, |p| async move {
        vec![
            (
                "screencast_start",
                p.screencast_start(vec![SourceType::Monitor], false)
                    .await
                    .map(|_| ()),
            ),
            (
                "file_choose",
                p.file_choose(false, vec![]).await.map(|_| ()),
            ),
            ("camera_open", p.camera_open().await.map(|_| ())),
            (
                "location_get",
                p.location_get(Accuracy::Coarse).await.map(|_| ()),
            ),
        ]
    })
    .await;
    fake.stop().await;
    for (name, result) in results {
        match result {
            Err(error) => assert_eq!(error.code, ErrorCode::Unavailable, "{name}: {error:?}"),
            Ok(()) => panic!("{name} must be unavailable without its portal interface"),
        }
    }
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "green after W4"]
async fn screenshot_unavailable_without_its_interface() {
    let (uri, fake) = with_portal(
        &[Iface::FileChooser, Iface::ScreenCast],
        RESPONSE_SUCCESS,
        |p| async move { p.screenshot().await },
    )
    .await;
    let methods = fake.methods();
    fake.stop().await;
    expect_code(uri, ErrorCode::Unavailable);
    assert!(methods.is_empty(), "nothing else was called: {methods:?}");
}
