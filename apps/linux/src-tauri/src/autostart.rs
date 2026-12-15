//! XDG autostart, off by default (plan 0072 D5): `<config_home>/autostart/sevn-app.desktop`
//! starts the app hidden in the tray at login. The contract's own writer replaces
//! `tauri-plugin-autostart`, which would add nothing but a second copy of this file format.

use std::io::ErrorKind;
use std::path::PathBuf;

use crate::error::{AppError, AppResult, ErrorCode};

pub struct Autostart {
    config_home: PathBuf,
    exec: PathBuf,
}

impl Autostart {
    pub fn new(config_home: PathBuf, exec: PathBuf) -> Self {
        Self { config_home, exec }
    }

    pub fn desktop_file(&self) -> PathBuf {
        self.config_home.join("autostart").join("sevn-app.desktop")
    }

    /// On when the entry exists.
    pub fn get(&self) -> AppResult<bool> {
        Ok(self.desktop_file().is_file())
    }

    /// Writes the entry (on) or removes it (off). Both are idempotent.
    pub fn set(&self, enabled: bool) -> AppResult<()> {
        let file = self.desktop_file();
        if enabled {
            if let Some(dir) = file.parent() {
                std::fs::create_dir_all(dir).map_err(|error| failed(&file, error))?;
            }
            std::fs::write(&file, self.entry()).map_err(|error| failed(&file, error))
        } else {
            match std::fs::remove_file(&file) {
                Err(error) if error.kind() != ErrorKind::NotFound => Err(failed(&file, error)),
                _ => Ok(()),
            }
        }
    }

    fn entry(&self) -> String {
        format!(
            "[Desktop Entry]\nType=Application\nName=sevn\nComment=Start sevn in the tray\n\
             Exec={} --hidden\nIcon=sevn-app\nTerminal=false\nX-GNOME-Autostart-enabled=true\n",
            exec_arg(&self.exec.to_string_lossy())
        )
    }
}

fn failed(file: &std::path::Path, error: std::io::Error) -> AppError {
    AppError::new(
        ErrorCode::Internal,
        format!(
            "cannot write the autostart entry {}: {error}",
            file.display()
        ),
    )
}

/// The program path as one `Exec=` argument (Desktop Entry spec): quoted when it holds a
/// reserved character, then string-escaped; `%` is doubled because it starts a field code.
fn exec_arg(path: &str) -> String {
    const RESERVED: &str = " \t\n\"'\\><~|&;$*?#()`";
    let quoted = if path.chars().any(|c| RESERVED.contains(c)) {
        let mut out = String::from("\"");
        for c in path.chars() {
            if matches!(c, '"' | '`' | '$' | '\\') {
                out.push('\\');
            }
            out.push(c);
        }
        out.push('"');
        out
    } else {
        path.to_owned()
    };
    quoted.replace('\\', "\\\\").replace('%', "%%")
}
