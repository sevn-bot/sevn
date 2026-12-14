//! XDG desktop portal wrappers (plan 0072 D6). Plan 0085 turns them into `device.*` tools.
//! A missing interface is `unavailable`; a user cancel is `cancelled`.

use serde::{Deserialize, Serialize};

use crate::error::{AppError, AppResult};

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
    _conn: zbus::Connection,
}

impl Portals {
    pub async fn session() -> AppResult<Self> {
        Err(AppError::not_implemented())
    }

    pub async fn with_connection(_conn: zbus::Connection) -> AppResult<Self> {
        Err(AppError::not_implemented())
    }

    pub async fn status(&self) -> PortalStatus {
        PortalStatus::default()
    }

    pub async fn screenshot(&self) -> AppResult<String> {
        Err(AppError::not_implemented())
    }

    pub async fn screencast_start(
        &self,
        _types: Vec<SourceType>,
        _persist: bool,
    ) -> AppResult<ScreencastSession> {
        Err(AppError::not_implemented())
    }

    pub async fn screencast_stop(&self, _session_id: &str) -> AppResult<()> {
        Err(AppError::not_implemented())
    }

    pub async fn file_choose(
        &self,
        _multiple: bool,
        _filters: Vec<FileFilter>,
    ) -> AppResult<Vec<String>> {
        Err(AppError::not_implemented())
    }

    pub async fn camera_open(&self) -> AppResult<u32> {
        Err(AppError::not_implemented())
    }

    pub async fn location_get(&self, _accuracy: Accuracy) -> AppResult<Location> {
        Err(AppError::not_implemented())
    }
}
