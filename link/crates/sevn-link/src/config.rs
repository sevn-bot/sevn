//! Command-line configuration for the sevn-link sidecar.

use std::path::PathBuf;

use thiserror::Error;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Config {
    pub sock: PathBuf,
    pub log_json: bool,
}

#[derive(Debug, Error, PartialEq, Eq)]
pub enum ConfigError {
    #[error("missing --sock <path>")]
    MissingSock,
    #[error("unknown argument: {0}")]
    UnknownArgument(String),
}

impl Config {
    pub fn parse(args: impl IntoIterator<Item = String>) -> Result<Self, ConfigError> {
        let mut sock: Option<PathBuf> = None;
        let mut log_json = false;
        let mut iter = args.into_iter();
        while let Some(arg) = iter.next() {
            match arg.as_str() {
                "--sock" => {
                    let value = iter.next().ok_or(ConfigError::MissingSock)?;
                    sock = Some(PathBuf::from(value));
                }
                "--log-json" => log_json = true,
                other if other.starts_with("--sock=") => {
                    sock = Some(PathBuf::from(&other["--sock=".len()..]));
                }
                other => return Err(ConfigError::UnknownArgument(other.to_owned())),
            }
        }
        Ok(Self {
            sock: sock.ok_or(ConfigError::MissingSock)?,
            log_json,
        })
    }
}
