//! A fake `org.freedesktop.portal.Desktop` served by the test on the session bus.
//!
//! Each portal method that the spec defines as a request returns a request handle and then
//! emits `org.freedesktop.portal.Request.Response(u response, a{sv} results)` on it, with the
//! response code the test picked (0 success, 1 cancelled by the user). The handle is the path
//! the spec lets clients predict: `/org/freedesktop/portal/desktop/request/<sender>/<token>`.
//! Interfaces the test does not list are not served at all, as on a backend that lacks them.

use std::collections::HashMap;
use std::os::unix::net::UnixStream;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex as StdMutex};
use std::time::Duration;

use tokio::sync::{Mutex, MutexGuard};
use zbus::message::Header;
use zbus::{Connection, DeserializeDict, OwnedObjectPath, Type, Variant};

use super::watcher::{claim_name, wait_name_free};

pub const PORTAL_NAME: &str = "org.freedesktop.portal.Desktop";
pub const DESKTOP_PATH: &str = "/org/freedesktop/portal/desktop";
pub const REQUEST_IFACE: &str = "org.freedesktop.portal.Request";
pub const LOCATION_IFACE: &str = "org.freedesktop.portal.Location";

/// What the fake answers.
pub const SCREENSHOT_URI: &str = "file:///tmp/sevn-fake-portal/screenshot-1.png";
pub const SCREENCAST_NODE: u32 = 42;
pub const CHOSEN_FILES: [&str; 2] = [
    "file:///tmp/sevn-fake-portal/a%20b.png",
    "file:///tmp/sevn-fake-portal/c.jpg",
];
pub const LATITUDE: f64 = 52.516_3;
pub const LONGITUDE: f64 = 13.377_7;
pub const ACCURACY_METRES: f64 = 25.0;

pub const RESPONSE_SUCCESS: u32 = 0;
pub const RESPONSE_CANCELLED: u32 = 1;

/// The portal name is one per bus: portal tests in one binary take turns.
pub static PORTAL_BUS_LOCK: Mutex<()> = Mutex::const_new(());

static TOKENS: AtomicU64 = AtomicU64::new(0);

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Iface {
    Screenshot,
    ScreenCast,
    FileChooser,
    Camera,
    Location,
    GlobalShortcuts,
    /// `org.freedesktop.host.portal.Registry` accepting `Register` (not in `ALL`).
    RegistryAccepts,
    /// `org.freedesktop.host.portal.Registry` refusing `Register`, as when no
    /// `<app id>.desktop` is installed (not in `ALL`).
    RegistryRefuses,
}

pub const ALL: [Iface; 6] = [
    Iface::Screenshot,
    Iface::ScreenCast,
    Iface::FileChooser,
    Iface::Camera,
    Iface::Location,
    Iface::GlobalShortcuts,
];

/// FileChooser filters on the wire: `a(sa(us))`, each pattern `(0 glob | 1 mime, text)`.
pub type Filters = Vec<(String, Vec<(u32, String)>)>;

/// One method call the fake received, with the options the tests assert on.
#[derive(Debug, Clone, Default)]
pub struct Call {
    /// `Interface.Method`, e.g. `ScreenCast.SelectSources`.
    pub method: String,
    /// The object path the call was made on (sessions) or the session handle it names.
    pub path: Option<String>,
    pub types: Option<u32>,
    pub multiple: Option<bool>,
    pub persist_mode: Option<u32>,
    pub filters: Option<Filters>,
    pub accuracy: Option<u32>,
}

#[derive(Debug, Default, DeserializeDict, Type)]
#[zbus(signature = "a{sv}")]
struct Options {
    handle_token: Option<String>,
    session_handle_token: Option<String>,
    types: Option<u32>,
    multiple: Option<bool>,
    persist_mode: Option<u32>,
    filters: Option<Filters>,
    accuracy: Option<u32>,
}

struct Shared {
    response: u32,
    calls: StdMutex<Vec<Call>>,
    /// Keeps the far ends of PipeWire remote sockets open while the test runs.
    sockets: StdMutex<Vec<UnixStream>>,
}

impl Shared {
    fn record(&self, method: &str, path: Option<String>, options: &Options) {
        self.calls.lock().expect("calls lock").push(Call {
            method: method.to_owned(),
            path,
            types: options.types,
            multiple: options.multiple,
            persist_mode: options.persist_mode,
            filters: options.filters.clone(),
            accuracy: options.accuracy,
        });
    }

    fn pipewire_remote(&self) -> zbus::fdo::Result<zbus::OwnedFd> {
        let (ours, theirs) =
            UnixStream::pair().map_err(|error| zbus::fdo::Error::IOError(error.to_string()))?;
        self.sockets.lock().expect("sockets lock").push(ours);
        Ok(zbus::OwnedFd::from(std::os::fd::OwnedFd::from(theirs)))
    }
}

fn sender_part(header: &Header<'_>) -> String {
    header
        .sender()
        .map(|sender| sender.as_str().trim_start_matches(':').replace('.', "_"))
        .unwrap_or_else(|| "unknown".to_owned())
}

fn token(given: Option<&str>) -> String {
    given.map_or_else(
        || format!("sevn_fake_{}", TOKENS.fetch_add(1, Ordering::Relaxed)),
        str::to_owned,
    )
}

fn object_path(text: String) -> OwnedObjectPath {
    OwnedObjectPath::try_from(text).expect("a valid object path")
}

fn request_path(header: &Header<'_>, options: &Options) -> OwnedObjectPath {
    object_path(format!(
        "{DESKTOP_PATH}/request/{}/{}",
        sender_part(header),
        token(options.handle_token.as_deref())
    ))
}

fn session_path(header: &Header<'_>, options: &Options) -> OwnedObjectPath {
    object_path(format!(
        "{DESKTOP_PATH}/session/{}/{}",
        sender_part(header),
        token(options.session_handle_token.as_deref())
    ))
}

type Results = HashMap<&'static str, Variant<'static>>;

/// Emits `Response` on `handle` shortly after the method has replied with it.
fn respond(
    conn: &Connection,
    header: &Header<'_>,
    handle: OwnedObjectPath,
    code: u32,
    results: Results,
) {
    let conn = conn.clone();
    let destination = header.sender().map(|sender| sender.as_str().to_owned());
    tokio::spawn(async move {
        tokio::time::sleep(Duration::from_millis(100)).await;
        let _ = conn
            .emit_signal(
                destination.as_deref(),
                handle.as_ref(),
                REQUEST_IFACE,
                "Response",
                &(code, results),
            )
            .await;
    });
}

struct Screenshot(Arc<Shared>);

#[zbus::interface(name = "org.freedesktop.portal.Screenshot")]
impl Screenshot {
    async fn screenshot(
        &self,
        #[zbus(header)] header: Header<'_>,
        #[zbus(connection)] conn: &Connection,
        _parent_window: &str,
        options: Options,
    ) -> OwnedObjectPath {
        self.0.record("Screenshot.Screenshot", None, &options);
        let handle = request_path(&header, &options);
        let mut results = Results::new();
        results.insert("uri", Variant::from(SCREENSHOT_URI));
        respond(conn, &header, handle.clone(), self.0.response, results);
        handle
    }

    // The portal spec names this property in lower case (zbus would publish `Version`).
    #[zbus(property, name = "version")]
    fn version(&self) -> u32 {
        2
    }
}

struct Session {
    shared: Arc<Shared>,
    path: String,
}

#[zbus::interface(name = "org.freedesktop.portal.Session")]
impl Session {
    fn close(&self) {
        self.shared.record(
            "Session.Close",
            Some(self.path.clone()),
            &Options::default(),
        );
    }

    // The portal spec names this property in lower case (zbus would publish `Version`).
    #[zbus(property, name = "version")]
    fn version(&self) -> u32 {
        1
    }
}

async fn serve_session(conn: &Connection, shared: &Arc<Shared>, path: &OwnedObjectPath) {
    let session = Session {
        shared: Arc::clone(shared),
        path: path.as_str().to_owned(),
    };
    let _ = conn.object_server().at(path.as_ref(), session).await;
}

struct ScreenCast(Arc<Shared>);

#[zbus::interface(name = "org.freedesktop.portal.ScreenCast")]
impl ScreenCast {
    async fn create_session(
        &self,
        #[zbus(header)] header: Header<'_>,
        #[zbus(connection)] conn: &Connection,
        options: Options,
    ) -> OwnedObjectPath {
        self.0.record("ScreenCast.CreateSession", None, &options);
        let handle = request_path(&header, &options);
        let session = session_path(&header, &options);
        serve_session(conn, &self.0, &session).await;
        let mut results = Results::new();
        results.insert("session_handle", Variant::from(session.as_str().to_owned()));
        respond(conn, &header, handle.clone(), self.0.response, results);
        handle
    }

    async fn select_sources(
        &self,
        #[zbus(header)] header: Header<'_>,
        #[zbus(connection)] conn: &Connection,
        session_handle: OwnedObjectPath,
        options: Options,
    ) -> OwnedObjectPath {
        let session = Some(session_handle.as_str().to_owned());
        self.0.record("ScreenCast.SelectSources", session, &options);
        let handle = request_path(&header, &options);
        respond(
            conn,
            &header,
            handle.clone(),
            self.0.response,
            Results::new(),
        );
        handle
    }

    async fn start(
        &self,
        #[zbus(header)] header: Header<'_>,
        #[zbus(connection)] conn: &Connection,
        session_handle: OwnedObjectPath,
        _parent_window: &str,
        options: Options,
    ) -> OwnedObjectPath {
        let session = Some(session_handle.as_str().to_owned());
        self.0.record("ScreenCast.Start", session, &options);
        let handle = request_path(&header, &options);
        let mut stream: HashMap<&'static str, Variant<'static>> = HashMap::new();
        stream.insert("source_type", Variant::from(1_u32));
        stream.insert("position", Variant::from((0_i32, 0_i32)));
        stream.insert("size", Variant::from((1920_i32, 1080_i32)));
        let mut results = Results::new();
        results.insert("streams", Variant::from(vec![(SCREENCAST_NODE, stream)]));
        respond(conn, &header, handle.clone(), self.0.response, results);
        handle
    }

    fn open_pipe_wire_remote(
        &self,
        session_handle: OwnedObjectPath,
        options: Options,
    ) -> zbus::fdo::Result<zbus::OwnedFd> {
        let session = Some(session_handle.as_str().to_owned());
        self.0
            .record("ScreenCast.OpenPipeWireRemote", session, &options);
        self.0.pipewire_remote()
    }

    #[zbus(property)]
    fn available_source_types(&self) -> u32 {
        3
    }

    #[zbus(property)]
    fn available_cursor_modes(&self) -> u32 {
        7
    }

    // The portal spec names this property in lower case (zbus would publish `Version`).
    #[zbus(property, name = "version")]
    fn version(&self) -> u32 {
        5
    }
}

struct FileChooser(Arc<Shared>);

#[zbus::interface(name = "org.freedesktop.portal.FileChooser")]
impl FileChooser {
    async fn open_file(
        &self,
        #[zbus(header)] header: Header<'_>,
        #[zbus(connection)] conn: &Connection,
        _parent_window: &str,
        _title: &str,
        options: Options,
    ) -> OwnedObjectPath {
        self.0.record("FileChooser.OpenFile", None, &options);
        let handle = request_path(&header, &options);
        let count = if options.multiple == Some(true) { 2 } else { 1 };
        let uris: Vec<String> = CHOSEN_FILES[..count]
            .iter()
            .map(|uri| (*uri).to_owned())
            .collect();
        let mut results = Results::new();
        results.insert("uris", Variant::from(uris));
        respond(conn, &header, handle.clone(), self.0.response, results);
        handle
    }

    // The portal spec names this property in lower case (zbus would publish `Version`).
    #[zbus(property, name = "version")]
    fn version(&self) -> u32 {
        4
    }
}

struct Camera(Arc<Shared>);

#[zbus::interface(name = "org.freedesktop.portal.Camera")]
impl Camera {
    async fn access_camera(
        &self,
        #[zbus(header)] header: Header<'_>,
        #[zbus(connection)] conn: &Connection,
        options: Options,
    ) -> OwnedObjectPath {
        self.0.record("Camera.AccessCamera", None, &options);
        let handle = request_path(&header, &options);
        respond(
            conn,
            &header,
            handle.clone(),
            self.0.response,
            Results::new(),
        );
        handle
    }

    fn open_pipe_wire_remote(&self, options: Options) -> zbus::fdo::Result<zbus::OwnedFd> {
        self.0.record("Camera.OpenPipeWireRemote", None, &options);
        self.0.pipewire_remote()
    }

    #[zbus(property)]
    fn is_camera_present(&self) -> bool {
        true
    }

    // The portal spec names this property in lower case (zbus would publish `Version`).
    #[zbus(property, name = "version")]
    fn version(&self) -> u32 {
        1
    }
}

struct Location(Arc<Shared>);

#[zbus::interface(name = "org.freedesktop.portal.Location")]
impl Location {
    async fn create_session(
        &self,
        #[zbus(header)] header: Header<'_>,
        #[zbus(connection)] conn: &Connection,
        options: Options,
    ) -> OwnedObjectPath {
        self.0.record("Location.CreateSession", None, &options);
        let session = session_path(&header, &options);
        serve_session(conn, &self.0, &session).await;
        session
    }

    async fn start(
        &self,
        #[zbus(header)] header: Header<'_>,
        #[zbus(connection)] conn: &Connection,
        session_handle: OwnedObjectPath,
        _parent_window: &str,
        options: Options,
    ) -> OwnedObjectPath {
        let session = Some(session_handle.as_str().to_owned());
        self.0.record("Location.Start", session, &options);
        let handle = request_path(&header, &options);
        respond(
            conn,
            &header,
            handle.clone(),
            self.0.response,
            Results::new(),
        );
        if self.0.response == RESPONSE_SUCCESS {
            let conn = conn.clone();
            let destination = header.sender().map(|sender| sender.as_str().to_owned());
            tokio::spawn(async move {
                // Repeat the fix for a while, so a client that subscribes after Start still
                // sees one, as with a real GeoClue backend.
                for _ in 0..30 {
                    tokio::time::sleep(Duration::from_millis(150)).await;
                    let mut fix: HashMap<&'static str, Variant<'static>> = HashMap::new();
                    fix.insert("Latitude", Variant::from(LATITUDE));
                    fix.insert("Longitude", Variant::from(LONGITUDE));
                    fix.insert("Accuracy", Variant::from(ACCURACY_METRES));
                    fix.insert("Altitude", Variant::from(34.0_f64));
                    fix.insert("Speed", Variant::from(0.0_f64));
                    fix.insert("Heading", Variant::from(0.0_f64));
                    fix.insert("Description", Variant::from(String::new()));
                    fix.insert("Timestamp", Variant::from((1_765_000_000_u64, 0_u64)));
                    let _ = conn
                        .emit_signal(
                            destination.as_deref(),
                            DESKTOP_PATH,
                            LOCATION_IFACE,
                            "LocationUpdated",
                            &(session_handle.as_ref(), fix),
                        )
                        .await;
                }
            });
        }
        handle
    }

    // The portal spec names this property in lower case (zbus would publish `Version`).
    #[zbus(property, name = "version")]
    fn version(&self) -> u32 {
        1
    }
}

struct GlobalShortcuts(Arc<Shared>);

#[zbus::interface(name = "org.freedesktop.portal.GlobalShortcuts")]
impl GlobalShortcuts {
    async fn create_session(
        &self,
        #[zbus(header)] header: Header<'_>,
        #[zbus(connection)] conn: &Connection,
        options: Options,
    ) -> OwnedObjectPath {
        self.0
            .record("GlobalShortcuts.CreateSession", None, &options);
        let handle = request_path(&header, &options);
        let session = session_path(&header, &options);
        serve_session(conn, &self.0, &session).await;
        let mut results = Results::new();
        results.insert("session_handle", Variant::from(session.as_str().to_owned()));
        respond(conn, &header, handle.clone(), self.0.response, results);
        handle
    }

    /// Binds every shortcut asked for, with the trigger it preferred.
    async fn bind_shortcuts(
        &self,
        #[zbus(header)] header: Header<'_>,
        #[zbus(connection)] conn: &Connection,
        session_handle: OwnedObjectPath,
        shortcuts: Vec<(String, HashMap<String, zbus::OwnedVariant>)>,
        _parent_window: &str,
        options: Options,
    ) -> OwnedObjectPath {
        let session = Some(session_handle.as_str().to_owned());
        self.0
            .record("GlobalShortcuts.BindShortcuts", session, &options);
        let handle = request_path(&header, &options);
        let bound: Vec<(String, HashMap<String, Variant<'static>>)> = shortcuts
            .into_iter()
            .map(|(id, info)| {
                let text = |key: &str| {
                    info.get(key)
                        .and_then(|value| String::try_from(value.try_clone().ok()?).ok())
                        .unwrap_or_default()
                };
                let mut out = HashMap::new();
                out.insert("description".to_owned(), Variant::from(text("description")));
                out.insert(
                    "trigger_description".to_owned(),
                    Variant::from(text("preferred_trigger")),
                );
                (id, out)
            })
            .collect();
        let mut results = Results::new();
        results.insert("shortcuts", Variant::from(bound));
        respond(conn, &header, handle.clone(), self.0.response, results);
        handle
    }

    // The portal spec names this property in lower case (zbus would publish `Version`).
    #[zbus(property, name = "version")]
    fn version(&self) -> u32 {
        1
    }
}

struct Registry {
    shared: Arc<Shared>,
    accept: bool,
}

#[zbus::interface(name = "org.freedesktop.host.portal.Registry")]
impl Registry {
    async fn register(
        &self,
        app_id: String,
        _options: HashMap<String, zbus::OwnedVariant>,
    ) -> zbus::fdo::Result<()> {
        let call = Call {
            method: "Registry.Register".to_owned(),
            path: Some(app_id.clone()),
            ..Call::default()
        };
        self.shared.calls.lock().expect("calls lock").push(call);
        if self.accept {
            Ok(())
        } else {
            Err(zbus::fdo::Error::AccessDenied(format!(
                "no {app_id}.desktop is installed"
            )))
        }
    }
}

pub struct FakePortal {
    conn: Connection,
    shared: Arc<Shared>,
    _turn: MutexGuard<'static, ()>,
}

impl FakePortal {
    /// Serves `ifaces` under `org.freedesktop.portal.Desktop`; every request answers `response`.
    pub async fn start(ifaces: &[Iface], response: u32) -> Self {
        let turn = PORTAL_BUS_LOCK.lock().await;
        let conn = Connection::session()
            .await
            .expect("connect to the session bus (run under make test-linux-app)");
        wait_name_free(&conn, PORTAL_NAME).await;
        let shared = Arc::new(Shared {
            response,
            calls: StdMutex::new(Vec::new()),
            sockets: StdMutex::new(Vec::new()),
        });
        let server = conn.object_server();
        for iface in ifaces {
            let shared = Arc::clone(&shared);
            let added = match iface {
                Iface::Screenshot => server.at(DESKTOP_PATH, Screenshot(shared)).await.map(drop),
                Iface::ScreenCast => server.at(DESKTOP_PATH, ScreenCast(shared)).await.map(drop),
                Iface::FileChooser => server.at(DESKTOP_PATH, FileChooser(shared)).await.map(drop),
                Iface::Camera => server.at(DESKTOP_PATH, Camera(shared)).await.map(drop),
                Iface::Location => server.at(DESKTOP_PATH, Location(shared)).await.map(drop),
                Iface::GlobalShortcuts => server
                    .at(DESKTOP_PATH, GlobalShortcuts(shared))
                    .await
                    .map(drop),
                Iface::RegistryAccepts | Iface::RegistryRefuses => server
                    .at(
                        DESKTOP_PATH,
                        Registry {
                            shared,
                            accept: *iface == Iface::RegistryAccepts,
                        },
                    )
                    .await
                    .map(drop),
            };
            added.expect("serve a fake portal interface");
        }
        claim_name(&conn, PORTAL_NAME)
            .await
            .expect("own org.freedesktop.portal.Desktop on the session bus");
        Self {
            conn,
            shared,
            _turn: turn,
        }
    }

    /// A separate client connection on the same bus, for `Portals::with_connection`.
    pub async fn client(&self) -> Connection {
        Connection::session().await.expect("a client connection")
    }

    pub fn calls(&self) -> Vec<Call> {
        self.shared.calls.lock().expect("calls lock").clone()
    }

    pub fn methods(&self) -> Vec<String> {
        self.calls().into_iter().map(|call| call.method).collect()
    }

    /// The calls of one method, in order.
    pub fn calls_of(&self, method: &str) -> Vec<Call> {
        self.calls()
            .into_iter()
            .filter(|call| call.method == method)
            .collect()
    }

    pub async fn stop(self) {
        let _ = self.conn.release_name(PORTAL_NAME).await;
    }
}
