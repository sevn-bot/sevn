//! The tray icon: reachability dot and waiting count (plan 0072 D5).

use serde::{Deserialize, Serialize};

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum TrayStatus {
    All,
    Some,
    None,
}

pub fn status_for(_reachable: usize, _total: usize) -> TrayStatus {
    TrayStatus::None
}

pub fn tooltip(_status: TrayStatus, _waiting: u32) -> String {
    String::new()
}

pub async fn host_present(_conn: &zbus::Connection) -> bool {
    false
}
