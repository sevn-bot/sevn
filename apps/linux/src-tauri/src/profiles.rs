//! Host profiles as opaque JSON in the Secret Service (Rust reads only `host_id` and
//! `device_key_id`), so a copied home directory alone holds nothing.

use crate::error::{AppError, AppResult};
use crate::secret::SecretStore;

pub async fn list(_store: &SecretStore) -> AppResult<Vec<serde_json::Value>> {
    Err(AppError::not_implemented())
}

pub async fn put(_store: &SecretStore, _profile: serde_json::Value) -> AppResult<()> {
    Err(AppError::not_implemented())
}

pub async fn delete(_store: &SecretStore, _host_id: &str) -> AppResult<()> {
    Err(AppError::not_implemented())
}
