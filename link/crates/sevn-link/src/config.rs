//! Command-line configuration for the sevn-link sidecar.

use std::path::PathBuf;

use thiserror::Error;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct EdgeConfig {
    pub url: String,
    pub host_id: String,
    pub host_seed: [u8; 32],
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Config {
    pub sock: PathBuf,
    pub log_json: bool,
    pub edge: Option<EdgeConfig>,
}

#[derive(Debug, Error, PartialEq, Eq)]
pub enum ConfigError {
    #[error("missing --sock <path>")]
    MissingSock,
    #[error("unknown argument: {0}")]
    UnknownArgument(String),
    #[error("--edge-url, --host-id and --host-key-file must be given together")]
    IncompleteEdge,
    #[error("cannot read host key file: {0}")]
    HostKey(String),
    #[error("host key file must contain 64 hex characters")]
    BadHostKey,
}

impl Config {
    pub fn parse(args: impl IntoIterator<Item = String>) -> Result<Self, ConfigError> {
        let mut sock: Option<PathBuf> = None;
        let mut log_json = false;
        let mut edge_url: Option<String> = None;
        let mut host_id: Option<String> = None;
        let mut host_key_file: Option<PathBuf> = None;
        let mut iter = args.into_iter();
        while let Some(arg) = iter.next() {
            match arg.as_str() {
                "--sock" => {
                    let value = iter.next().ok_or(ConfigError::MissingSock)?;
                    sock = Some(PathBuf::from(value));
                }
                "--log-json" => log_json = true,
                "--edge-url" => {
                    edge_url = Some(iter.next().ok_or(ConfigError::IncompleteEdge)?);
                }
                "--host-id" => {
                    host_id = Some(iter.next().ok_or(ConfigError::IncompleteEdge)?);
                }
                "--host-key-file" => {
                    host_key_file = Some(PathBuf::from(
                        iter.next().ok_or(ConfigError::IncompleteEdge)?,
                    ));
                }
                other if other.starts_with("--sock=") => {
                    sock = Some(PathBuf::from(&other["--sock=".len()..]));
                }
                other => return Err(ConfigError::UnknownArgument(other.to_owned())),
            }
        }
        let edge = match (edge_url, host_id, host_key_file) {
            (None, None, None) => None,
            (Some(url), Some(host_id), Some(path)) => Some(EdgeConfig {
                url,
                host_id,
                host_seed: read_seed(&path)?,
            }),
            _ => return Err(ConfigError::IncompleteEdge),
        };
        Ok(Self {
            sock: sock.ok_or(ConfigError::MissingSock)?,
            log_json,
            edge,
        })
    }
}

fn read_seed(path: &std::path::Path) -> Result<[u8; 32], ConfigError> {
    let text = std::fs::read_to_string(path)
        .map_err(|err| ConfigError::HostKey(err.kind().to_string()))?;
    let trimmed = text.trim();
    let bytes = hex::decode(trimmed).map_err(|_| ConfigError::BadHostKey)?;
    let mut seed = [0_u8; 32];
    if bytes.len() != seed.len() {
        return Err(ConfigError::BadHostKey);
    }
    seed.copy_from_slice(&bytes);
    Ok(seed)
}
