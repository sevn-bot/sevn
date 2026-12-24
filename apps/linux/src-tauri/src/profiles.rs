//! Host profiles as opaque JSON in the Secret Service (Rust reads only `host_id` and
//! `device_key_id`), so a copied home directory alone holds nothing.

use serde_json::Value;

use crate::error::{AppError, AppResult, ErrorCode};
use crate::keys;
use crate::secret::{ItemKind, SecretStore};

const LABEL: &str = "sevn host profile";

/// Every stored profile. An item that is not a JSON object is skipped.
pub async fn list(store: &SecretStore) -> AppResult<Vec<Value>> {
    Ok(store
        .list(ItemKind::Profile)
        .await?
        .into_iter()
        .filter_map(|(_, bytes)| serde_json::from_slice::<Value>(&bytes).ok())
        .filter(Value::is_object)
        .collect())
}

/// Stores `profile` under its `host_id`, replacing the previous one.
pub async fn put(store: &SecretStore, profile: Value) -> AppResult<()> {
    let host_id = host_id(&profile)?.to_owned();
    if profile.get("device_key_x25519").is_some() {
        return Err(AppError::new(
            ErrorCode::InvalidInput,
            "this app does not support X25519 push keys",
        ));
    }
    match profile.get("device_key_id").and_then(Value::as_str) {
        Some(key_id) => keys::validate_key_id(key_id)?,
        None => return Err(invalid()),
    }
    let bytes = serde_json::to_vec(&profile)
        .map_err(|error| AppError::new(ErrorCode::Internal, format!("profile JSON: {error}")))?;
    store.put(ItemKind::Profile, &host_id, LABEL, &bytes).await
}

/// Deletes the profile of `host_id` and its device key. An absent profile is Ok.
pub async fn delete(store: &SecretStore, host_id: &str) -> AppResult<()> {
    if host_id.is_empty() {
        return Err(invalid());
    }
    if let Some(bytes) = store.get(ItemKind::Profile, host_id).await? {
        let key_id = serde_json::from_slice::<Value>(&bytes)
            .ok()
            .and_then(|profile| profile.get("device_key_id")?.as_str().map(str::to_owned));
        if let Some(key_id) = key_id.filter(|id| keys::validate_key_id(id).is_ok()) {
            keys::delete(store, &key_id).await?;
        }
    }
    store.delete(ItemKind::Profile, host_id).await
}

fn host_id(profile: &Value) -> AppResult<&str> {
    profile
        .get("host_id")
        .and_then(Value::as_str)
        .filter(|id| !id.is_empty())
        .ok_or_else(invalid)
}

fn invalid() -> AppError {
    AppError::new(
        ErrorCode::InvalidInput,
        "a profile is a JSON object with a host_id and a device_key_id",
    )
}
