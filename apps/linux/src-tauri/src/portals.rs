//! XDG desktop portal wrappers (plan 0072 D6). Plan 0085 turns them into `device.*` tools.
//! A missing interface is `unavailable`; a user cancel is `cancelled`.
//!
//! Every call first introspects `org.freedesktop.portal.Desktop` for the interface (the
//! frontend exports only the interfaces some backend implements), because ashpd treats most
//! lookup failures as "version 1" and would only fail later, on the method call.

use std::collections::HashMap;
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::Duration;

use ashpd::desktop::camera::{Camera, CameraAccessOptions, OpenPipeWireRemoteOptions};
use ashpd::desktop::file_chooser::{self, FileChooserProxy, OpenFileOptions};
use ashpd::desktop::location::{self, LocationProxy};
use ashpd::desktop::screencast::{self, Screencast, SelectSourcesOptions, StartCastOptions};
use ashpd::desktop::screenshot::{ScreenshotOptions, ScreenshotProxy};
use ashpd::desktop::{CreateSessionOptions, PersistMode, ResponseError, Session};
use futures_util::StreamExt as _;
use serde::{Deserialize, Serialize};
use tokio::sync::Mutex;

use crate::error::{AppError, AppResult, ErrorCode};

const PORTAL_DEST: &str = "org.freedesktop.portal.Desktop";
const PORTAL_PATH: &str = "/org/freedesktop/portal/desktop";
pub(crate) const SCREENSHOT: &str = "org.freedesktop.portal.Screenshot";
pub(crate) const SCREENCAST: &str = "org.freedesktop.portal.ScreenCast";
pub(crate) const FILE_CHOOSER: &str = "org.freedesktop.portal.FileChooser";
pub(crate) const CAMERA: &str = "org.freedesktop.portal.Camera";
pub(crate) const LOCATION: &str = "org.freedesktop.portal.Location";
pub(crate) const GLOBAL_SHORTCUTS: &str = "org.freedesktop.portal.GlobalShortcuts";

/// How long the presence check waits for the portal service.
const LOOKUP_TIMEOUT: Duration = Duration::from_secs(2);
/// How long `location_get` waits for the first fix after the user allowed it.
const FIX_TIMEOUT: Duration = Duration::from_secs(30);
/// How long the camera node lookup waits for PipeWire.
#[cfg(target_os = "linux")]
const PIPEWIRE_TIMEOUT: Duration = Duration::from_secs(5);
/// Limits on what the web side may pass to the file chooser.
const MAX_FILTERS: usize = 32;
const MAX_PATTERNS: usize = 64;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
pub struct PortalStatus {
    pub screenshot: bool,
    pub screencast: bool,
    pub file_chooser: bool,
    pub camera: bool,
    pub location: bool,
    pub global_shortcuts: bool,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum SourceType {
    Monitor,
    Window,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct FileFilter {
    pub name: String,
    pub patterns: Vec<String>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ScreencastSession {
    pub session_id: String,
    pub node_id: u32,
}

#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
pub struct Location {
    pub latitude: f64,
    pub longitude: f64,
    pub accuracy: f64,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Accuracy {
    Coarse,
    Exact,
}

pub struct Portals {
    conn: zbus::Connection,
    /// Running screencasts by the id `screencast_start` handed out.
    casts: Mutex<HashMap<String, Session<Screencast>>>,
    next_cast: AtomicU64,
}

/// The interfaces the portal service on `conn` exports; empty when it does not answer.
async fn exported(conn: &zbus::Connection) -> String {
    let call = conn.call_method(
        Some(PORTAL_DEST),
        PORTAL_PATH,
        Some("org.freedesktop.DBus.Introspectable"),
        "Introspect",
        &(),
    );
    match tokio::time::timeout(LOOKUP_TIMEOUT, call).await {
        Ok(Ok(reply)) => reply.body().deserialize::<String>().unwrap_or_default(),
        _ => String::new(),
    }
}

fn lists(xml: &str, iface: &str) -> bool {
    xml.contains(&format!("<interface name=\"{iface}\""))
}

/// True when the portal service on `conn` serves `iface`.
pub(crate) async fn has_interface(conn: &zbus::Connection, iface: &str) -> bool {
    lists(&exported(conn).await, iface)
}

fn unavailable(iface: &str) -> AppError {
    AppError::new(
        ErrorCode::Unavailable,
        format!("the desktop portal does not offer {iface}"),
    )
}

/// Maps an ashpd failure of `what` to the D3 error codes.
fn portal_error(what: &str, error: ashpd::Error) -> AppError {
    match error {
        ashpd::Error::Response(ResponseError::Cancelled)
        | ashpd::Error::Portal(ashpd::PortalError::Cancelled(_)) => {
            AppError::new(ErrorCode::Cancelled, format!("{what} was cancelled"))
        }
        ashpd::Error::PortalNotFound(iface) => unavailable(iface.as_str()),
        ashpd::Error::Portal(ashpd::PortalError::NotAllowed(detail)) => AppError::new(
            ErrorCode::Unavailable,
            format!("{what} is not allowed: {detail}"),
        ),
        ashpd::Error::RequiresVersion(required, current) => AppError::new(
            ErrorCode::Unavailable,
            format!("{what} needs portal version {required}, the desktop offers {current}"),
        ),
        other => AppError::new(ErrorCode::Internal, format!("{what} failed: {other}")),
    }
}

fn source_types(types: &[SourceType]) -> AppResult<screencast::SourceType> {
    if types.is_empty() {
        return Err(AppError::new(
            ErrorCode::InvalidInput,
            "pick at least one screencast source type",
        ));
    }
    Ok(types
        .iter()
        .fold(screencast::SourceType::empty(), |all, kind| {
            all | match kind {
                SourceType::Monitor => screencast::SourceType::MONITOR,
                SourceType::Window => screencast::SourceType::WINDOW,
            }
        }))
}

fn file_filters(filters: &[FileFilter]) -> AppResult<Vec<file_chooser::FileFilter>> {
    if filters.len() > MAX_FILTERS {
        return Err(AppError::new(
            ErrorCode::InvalidInput,
            format!("at most {MAX_FILTERS} file filters"),
        ));
    }
    filters
        .iter()
        .map(|filter| {
            let usable = !filter.name.trim().is_empty()
                && !filter.patterns.is_empty()
                && filter.patterns.len() <= MAX_PATTERNS
                && filter.patterns.iter().all(|p| !p.trim().is_empty());
            if !usable {
                return Err(AppError::new(
                    ErrorCode::InvalidInput,
                    format!(
                        "a file filter needs a name and 1 to {MAX_PATTERNS} non-empty patterns"
                    ),
                ));
            }
            Ok(filter
                .patterns
                .iter()
                .fold(file_chooser::FileFilter::new(&filter.name), |out, p| {
                    out.glob(p)
                }))
        })
        .collect()
}

impl Portals {
    /// Portals on the user's session bus.
    pub async fn session() -> AppResult<Self> {
        let conn = zbus::Connection::session().await.map_err(|error| {
            AppError::new(
                ErrorCode::Unavailable,
                format!("no D-Bus session bus for the desktop portals: {error}"),
            )
        })?;
        Self::with_connection(conn).await
    }

    /// Portals reached over `conn` (the tests pass a connection to their fake portal's bus).
    pub async fn with_connection(conn: zbus::Connection) -> AppResult<Self> {
        Ok(Self {
            conn,
            casts: Mutex::new(HashMap::new()),
            next_cast: AtomicU64::new(1),
        })
    }

    async fn require(&self, iface: &str) -> AppResult<()> {
        if has_interface(&self.conn, iface).await {
            Ok(())
        } else {
            Err(unavailable(iface))
        }
    }

    /// Which of the six interfaces the portal service offers.
    pub async fn status(&self) -> PortalStatus {
        let xml = exported(&self.conn).await;
        PortalStatus {
            screenshot: lists(&xml, SCREENSHOT),
            screencast: lists(&xml, SCREENCAST),
            file_chooser: lists(&xml, FILE_CHOOSER),
            camera: lists(&xml, CAMERA),
            location: lists(&xml, LOCATION),
            global_shortcuts: lists(&xml, GLOBAL_SHORTCUTS),
        }
    }

    /// Takes a screenshot; returns the `file://` URI the portal saved it to.
    pub async fn screenshot(&self) -> AppResult<String> {
        const WHAT: &str = "the screenshot";
        self.require(SCREENSHOT).await?;
        let proxy = ScreenshotProxy::with_connection(self.conn.clone())
            .await
            .map_err(|e| portal_error(WHAT, e))?;
        let shot = proxy
            .screenshot(None, ScreenshotOptions::default())
            .await
            .and_then(|request| request.response())
            .map_err(|e| portal_error(WHAT, e))?;
        Ok(shot.uri().as_str().to_owned())
    }

    /// Starts a screencast of the sources the user picks; returns its id and PipeWire node.
    pub async fn screencast_start(
        &self,
        types: Vec<SourceType>,
        persist: bool,
    ) -> AppResult<ScreencastSession> {
        const WHAT: &str = "the screencast";
        let sources = source_types(&types)?;
        self.require(SCREENCAST).await?;
        let proxy = Screencast::with_connection(self.conn.clone())
            .await
            .map_err(|e| portal_error(WHAT, e))?;
        let session = proxy
            .create_session(CreateSessionOptions::default())
            .await
            .map_err(|e| portal_error(WHAT, e))?;
        let mut options = SelectSourcesOptions::default().set_sources(sources);
        if persist {
            options = options.set_persist_mode(PersistMode::Application);
        }
        let started = async {
            proxy.select_sources(&session, options).await?.response()?;
            proxy
                .start(&session, None, StartCastOptions::default())
                .await?
                .response()
        }
        .await;
        let node = match started {
            Ok(streams) => streams
                .streams()
                .first()
                .map(screencast::Stream::pipe_wire_node_id)
                .ok_or_else(|| {
                    AppError::new(
                        ErrorCode::Internal,
                        "the screencast started without a stream",
                    )
                }),
            Err(error) => Err(portal_error(WHAT, error)),
        };
        let node_id = match node {
            Ok(node_id) => node_id,
            Err(error) => {
                let _ = session.close().await;
                return Err(error);
            }
        };
        let session_id = format!("cast-{}", self.next_cast.fetch_add(1, Ordering::Relaxed));
        self.casts.lock().await.insert(session_id.clone(), session);
        Ok(ScreencastSession {
            session_id,
            node_id,
        })
    }

    /// Ends a screencast `screencast_start` returned.
    pub async fn screencast_stop(&self, session_id: &str) -> AppResult<()> {
        // Hold the map lock across Close so a concurrent stop waits: it sees the session
        // only while the close failed, and never gets `not_found` while a close is in flight.
        let mut casts = self.casts.lock().await;
        let Some(session) = casts.get(session_id) else {
            return Err(AppError::new(
                ErrorCode::NotFound,
                format!("no running screencast {session_id}"),
            ));
        };
        session
            .close()
            .await
            .map_err(|e| portal_error("stopping the screencast", e))?;
        casts.remove(session_id);
        Ok(())
    }

    /// Lets the user pick files; returns their URIs as the portal gave them.
    pub async fn file_choose(
        &self,
        multiple: bool,
        filters: Vec<FileFilter>,
    ) -> AppResult<Vec<String>> {
        const WHAT: &str = "the file chooser";
        let filters = file_filters(&filters)?;
        self.require(FILE_CHOOSER).await?;
        let proxy = FileChooserProxy::with_connection(self.conn.clone())
            .await
            .map_err(|e| portal_error(WHAT, e))?;
        let options = OpenFileOptions::default()
            .set_multiple(multiple)
            .set_filters(filters);
        let title = if multiple {
            "Choose files"
        } else {
            "Choose a file"
        };
        let chosen = proxy
            .open_file(None, title, options)
            .await
            .and_then(|request| request.response())
            .map_err(|e| portal_error(WHAT, e))?;
        Ok(chosen
            .uris()
            .iter()
            .map(|uri| uri.as_str().to_owned())
            .collect())
    }

    /// Asks for camera access, then returns the PipeWire node of the first camera.
    pub async fn camera_open(&self) -> AppResult<u32> {
        const WHAT: &str = "camera access";
        self.require(CAMERA).await?;
        let proxy = Camera::with_connection(self.conn.clone())
            .await
            .map_err(|e| portal_error(WHAT, e))?;
        if matches!(proxy.is_present().await, Ok(false)) {
            return Err(AppError::new(
                ErrorCode::Unavailable,
                "no camera is present",
            ));
        }
        proxy
            .request_access(CameraAccessOptions::default())
            .await
            .and_then(|request| request.response())
            .map_err(|e| portal_error(WHAT, e))?;
        let remote = proxy
            .open_pipe_wire_remote(OpenPipeWireRemoteOptions::default())
            .await
            .map_err(|e| portal_error(WHAT, e))?;
        camera_node(remote).await
    }

    /// One location fix at the requested accuracy.
    pub async fn location_get(&self, accuracy: Accuracy) -> AppResult<Location> {
        const WHAT: &str = "the location request";
        self.require(LOCATION).await?;
        let proxy = LocationProxy::with_connection(self.conn.clone())
            .await
            .map_err(|e| portal_error(WHAT, e))?;
        let level = match accuracy {
            Accuracy::Coarse => location::Accuracy::City,
            Accuracy::Exact => location::Accuracy::Exact,
        };
        let session = proxy
            .create_session(location::CreateSessionOptions::default().set_accuracy(level))
            .await
            .map_err(|e| portal_error(WHAT, e))?;
        let fix = async {
            let mut fixes = proxy
                .receive_location_updated()
                .await
                .map_err(|e| portal_error(WHAT, e))?;
            proxy
                .start(&session, None, location::StartOptions::default())
                .await
                .and_then(|request| request.response())
                .map_err(|e| portal_error(WHAT, e))?;
            let first = tokio::time::timeout(FIX_TIMEOUT, fixes.next()).await;
            match first {
                Ok(Some(fix)) => Ok(Location {
                    latitude: fix.latitude(),
                    longitude: fix.longitude(),
                    accuracy: fix.accuracy(),
                }),
                Ok(None) => Err(AppError::new(
                    ErrorCode::Internal,
                    "the location portal stopped before sending a fix",
                )),
                Err(_) => Err(AppError::new(
                    ErrorCode::Unavailable,
                    format!("no location fix within {} s", FIX_TIMEOUT.as_secs()),
                )),
            }
        }
        .await;
        let _ = session.close().await;
        fix
    }
}

/// Finds the first camera node behind the PipeWire remote the Camera portal opened.
#[cfg(target_os = "linux")]
async fn camera_node(remote: std::os::fd::OwnedFd) -> AppResult<u32> {
    let (tx, rx) = tokio::sync::oneshot::channel();
    std::thread::Builder::new()
        .name("sevn-camera-node".to_owned())
        .spawn(move || {
            let _ = tx.send(pipewire_camera_node(remote));
        })
        .map_err(|error| {
            AppError::new(
                ErrorCode::Internal,
                format!("could not start the PipeWire lookup: {error}"),
            )
        })?;
    // The loop ends itself after PIPEWIRE_TIMEOUT; the margin covers a slow thread start.
    match tokio::time::timeout(PIPEWIRE_TIMEOUT + Duration::from_secs(2), rx).await {
        Ok(Ok(found)) => found,
        _ => Err(AppError::new(
            ErrorCode::Unavailable,
            "PipeWire did not list the camera in time",
        )),
    }
}

#[cfg(not(target_os = "linux"))]
async fn camera_node(_remote: std::os::fd::OwnedFd) -> AppResult<u32> {
    Err(AppError::new(
        ErrorCode::Unavailable,
        "camera nodes need PipeWire (Linux only)",
    ))
}

/// Runs a PipeWire loop on `remote` until the registry has been listed once (core `done`), an
/// error, or the timeout; returns the first node with `media.role = Camera`.
#[cfg(target_os = "linux")]
fn pipewire_camera_node(remote: std::os::fd::OwnedFd) -> AppResult<u32> {
    use std::cell::{Cell, RefCell};
    use std::rc::Rc;

    let failed =
        |error: pipewire::Error| AppError::new(ErrorCode::Internal, format!("PipeWire: {error}"));
    let main_loop = pipewire::main_loop::MainLoopRc::new(None).map_err(failed)?;
    let context = pipewire::context::ContextRc::new(&main_loop, None).map_err(failed)?;
    let core = context.connect_fd(remote, None).map_err(failed)?;
    let registry = core.get_registry().map_err(failed)?;

    let found = Rc::new(Cell::new(None::<u32>));
    let problem = Rc::new(RefCell::new(None::<String>));
    let _registry_listener = registry
        .add_listener_local()
        .global({
            let found = Rc::clone(&found);
            move |global| {
                let camera = global
                    .props
                    .is_some_and(|props| props.get("media.role") == Some("Camera"));
                if camera && found.get().is_none() {
                    found.set(Some(global.id));
                }
            }
        })
        .register();
    let pending = core.sync(0).map_err(failed)?;
    let _core_listener = core
        .add_listener_local()
        .done({
            let main_loop = main_loop.clone();
            move |id, seq| {
                if id == pipewire::core::PW_ID_CORE && seq == pending {
                    main_loop.quit();
                }
            }
        })
        .error({
            let main_loop = main_loop.clone();
            let problem = Rc::clone(&problem);
            move |_id, _seq, _res, message| {
                *problem.borrow_mut() = Some(message.to_owned());
                main_loop.quit();
            }
        })
        .register();
    let timer = main_loop.loop_().add_timer({
        let main_loop = main_loop.clone();
        let problem = Rc::clone(&problem);
        move |_| {
            *problem.borrow_mut() = Some("timed out".to_owned());
            main_loop.quit();
        }
    });
    let _ = timer.update_timer(Some(PIPEWIRE_TIMEOUT), None);
    main_loop.run();

    let problem = problem.borrow_mut().take();
    match (found.get(), problem) {
        (Some(node), _) => Ok(node),
        (None, Some(problem)) => Err(AppError::new(
            ErrorCode::Unavailable,
            format!("PipeWire did not list a camera: {problem}"),
        )),
        (None, None) => Err(AppError::new(
            ErrorCode::Unavailable,
            "PipeWire lists no camera behind the portal",
        )),
    }
}
