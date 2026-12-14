//! The Secret Service store: device keys and host profiles (plan 0072 D3, D3a, D3b).
//!
//! Every item carries `app=sevn-app` and `kind=device_key|profile`; key items add
//! `key=<key_id>`, profile items add `host=<host_id>`.

use crate::error::{AppError, AppResult};

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ItemKind {
    DeviceKey,
    Profile,
}

pub struct SecretStore {
    _private: (),
}

impl SecretStore {
    pub async fn connect() -> AppResult<Self> {
        Err(AppError::not_implemented())
    }

    pub async fn put(
        &self,
        _kind: ItemKind,
        _id: &str,
        _label: &str,
        _secret: &[u8],
    ) -> AppResult<()> {
        Err(AppError::not_implemented())
    }

    pub async fn get(&self, _kind: ItemKind, _id: &str) -> AppResult<Option<Vec<u8>>> {
        Err(AppError::not_implemented())
    }

    pub async fn delete(&self, _kind: ItemKind, _id: &str) -> AppResult<()> {
        Err(AppError::not_implemented())
    }

    pub async fn list(&self, _kind: ItemKind) -> AppResult<Vec<(String, Vec<u8>)>> {
        Err(AppError::not_implemented())
    }
}
