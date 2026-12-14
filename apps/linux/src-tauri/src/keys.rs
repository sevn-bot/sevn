//! Per-host Ed25519 device keys. The 32-byte seed lives only in the Secret Service and in this
//! module; commands return public keys and signatures, never the seed.

use crate::error::{AppError, AppResult};
use crate::secret::SecretStore;

pub const KEY_ID_PREFIX: &str = "dk_";

pub fn validate_key_id(_key_id: &str) -> AppResult<()> {
    Err(AppError::not_implemented())
}

pub fn sign_with_seed(_seed: &[u8; 32], _message: &[u8]) -> [u8; 64] {
    [0; 64]
}

pub fn public_key_for_seed(_seed: &[u8; 32]) -> [u8; 32] {
    [0; 32]
}

pub async fn create(_store: &SecretStore, _key_id: &str) -> AppResult<String> {
    Err(AppError::not_implemented())
}

pub async fn sign(_store: &SecretStore, _key_id: &str, _message: &[u8]) -> AppResult<String> {
    Err(AppError::not_implemented())
}

pub async fn delete(_store: &SecretStore, _key_id: &str) -> AppResult<()> {
    Err(AppError::not_implemented())
}
