//! A fake `org.kde.StatusNotifierWatcher` on the session bus (what waybar's tray, quickshell
//! and GNOME's AppIndicator extension provide), for `tray::host_present`.

use std::time::Duration;

use tokio::sync::{Mutex, MutexGuard};
use zbus::Connection;

pub const WATCHER_NAME: &str = "org.kde.StatusNotifierWatcher";
pub const WATCHER_PATH: &str = "/StatusNotifierWatcher";

/// The watcher name is one per bus: tray tests in one binary take turns.
pub static TRAY_BUS_LOCK: Mutex<()> = Mutex::const_new(());

struct Watcher {
    host_registered: bool,
}

#[zbus::interface(name = "org.kde.StatusNotifierWatcher")]
impl Watcher {
    fn register_status_notifier_item(&self, _service: &str) {}

    fn register_status_notifier_host(&self, _service: &str) {}

    #[zbus(property)]
    fn is_status_notifier_host_registered(&self) -> bool {
        self.host_registered
    }

    #[zbus(property)]
    fn registered_status_notifier_items(&self) -> Vec<String> {
        Vec::new()
    }

    #[zbus(property)]
    fn protocol_version(&self) -> i32 {
        0
    }
}

pub struct FakeWatcher {
    conn: Connection,
}

impl FakeWatcher {
    /// Serves the watcher and owns its well-known name until dropped.
    pub async fn start(host_registered: bool) -> zbus::Result<Self> {
        let conn = Connection::session().await?;
        conn.object_server()
            .at(WATCHER_PATH, Watcher { host_registered })
            .await?;
        claim_name(&conn, WATCHER_NAME).await?;
        Ok(Self { conn })
    }

    pub async fn stop(self) {
        let _ = self.conn.release_name(WATCHER_NAME).await;
    }
}

/// Requests `name`, retrying while a previous test's connection still holds it.
pub async fn claim_name(conn: &Connection, name: &str) -> zbus::Result<()> {
    let mut last = None;
    for _ in 0..100 {
        match conn.request_name(name).await {
            Ok(()) => return Ok(()),
            Err(error) => last = Some(error),
        }
        tokio::time::sleep(Duration::from_millis(50)).await;
    }
    Err(last.unwrap_or_else(|| zbus::Error::Failure(format!("could not own {name}"))))
}

/// Waits until nobody owns `name` on the session bus (the previous owner has gone).
pub async fn wait_name_free(conn: &Connection, name: &str) {
    for _ in 0..100 {
        let reply = conn
            .call_method(
                Some("org.freedesktop.DBus"),
                "/org/freedesktop/DBus",
                Some("org.freedesktop.DBus"),
                "NameHasOwner",
                &(name,),
            )
            .await;
        let owned = reply
            .ok()
            .and_then(|message| message.body().deserialize::<bool>().ok());
        if owned == Some(false) {
            return;
        }
        tokio::time::sleep(Duration::from_millis(50)).await;
    }
    panic!("{name} is still owned on the session bus");
}

/// Takes the tray bus lock and makes sure no watcher is left over from another test.
pub async fn tray_bus() -> (MutexGuard<'static, ()>, Connection) {
    let guard = TRAY_BUS_LOCK.lock().await;
    let conn = Connection::session()
        .await
        .expect("connect to the session bus (run under make test-linux-app)");
    wait_name_free(&conn, WATCHER_NAME).await;
    (guard, conn)
}
