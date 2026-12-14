//! XDG autostart, off by default (plan 0072 D5).

use std::path::PathBuf;

use crate::error::{AppError, AppResult};

pub struct Autostart {
    config_home: PathBuf,
    exec: PathBuf,
}

impl Autostart {
    pub fn new(config_home: PathBuf, exec: PathBuf) -> Self {
        Self { config_home, exec }
    }

    pub fn desktop_file(&self) -> PathBuf {
        let _ = &self.exec;
        self.config_home.join("autostart").join("sevn-app.desktop")
    }

    pub fn get(&self) -> AppResult<bool> {
        Err(AppError::not_implemented())
    }

    pub fn set(&self, _enabled: bool) -> AppResult<()> {
        Err(AppError::not_implemented())
    }
}
