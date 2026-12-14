//! Command errors. Every error crosses IPC as `{"code": "...", "message": "..."}`.

use serde::{Deserialize, Serialize};

/// Stable error codes (plan 0072 D3). The web adapter maps them to typed errors.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ErrorCode {
    KeyringLocked,
    KeyringUnavailable,
    NotFound,
    InvalidInput,
    Unavailable,
    Cancelled,
    Internal,
    NotImplemented,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize, thiserror::Error)]
#[error("{code:?}: {message}")]
pub struct AppError {
    pub code: ErrorCode,
    pub message: String,
}

impl AppError {
    pub fn new(code: ErrorCode, message: impl Into<String>) -> Self {
        Self {
            code,
            message: message.into(),
        }
    }

    pub fn not_implemented() -> Self {
        Self::new(ErrorCode::NotImplemented, "not implemented")
    }
}

pub type AppResult<T> = Result<T, AppError>;
