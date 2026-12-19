//! Per-host Ed25519 device keys. The 32-byte seed lives only in the Secret Service and in this
//! module; commands return public keys and signatures, never the seed.
//!
//! Keys are addressed by a client-chosen `key_id` (`dk_` + 26 base32 characters, plan 0072
//! D3a). Public keys and signatures are base64url without padding, as in plan 0055.

use base64::engine::general_purpose::URL_SAFE_NO_PAD;
use base64::Engine;
use ed25519_dalek::{Signer, SigningKey};
use zeroize::Zeroizing;

use crate::error::{AppError, AppResult, ErrorCode};
use crate::secret::{ItemKind, SecretStore};

pub const KEY_ID_PREFIX: &str = "dk_";
const KEY_ID_TOKEN_LEN: usize = 26;
const SEED_LEN: usize = 32;
const LABEL: &str = "sevn device key";

/// `InvalidInput` unless `key_id` is `dk_` followed by 26 characters of `[a-z2-7]`.
pub fn validate_key_id(key_id: &str) -> AppResult<()> {
    let valid = key_id.strip_prefix(KEY_ID_PREFIX).is_some_and(|token| {
        token.len() == KEY_ID_TOKEN_LEN
            && token
                .bytes()
                .all(|byte| byte.is_ascii_lowercase() || (b'2'..=b'7').contains(&byte))
    });
    if valid {
        Ok(())
    } else {
        Err(AppError::new(
            ErrorCode::InvalidInput,
            "a key id is dk_ followed by 26 characters of a-z and 2-7",
        ))
    }
}

/// The RFC 8032 Ed25519 signature of `message` by the key with this seed.
pub fn sign_with_seed(seed: &[u8; 32], message: &[u8]) -> [u8; 64] {
    SigningKey::from_bytes(seed).sign(message).to_bytes()
}

/// The raw Ed25519 public key for this seed.
pub fn public_key_for_seed(seed: &[u8; 32]) -> [u8; 32] {
    SigningKey::from_bytes(seed).verifying_key().to_bytes()
}

/// Makes a new key, stores its seed under `key_id` and returns the base64url public key.
pub async fn create(store: &SecretStore, key_id: &str) -> AppResult<String> {
    validate_key_id(key_id)?;
    let mut seed = Zeroizing::new([0_u8; SEED_LEN]);
    getrandom::fill(seed.as_mut()).map_err(|error| {
        AppError::new(
            ErrorCode::Internal,
            format!("no randomness for a key: {error}"),
        )
    })?;
    store
        .put(ItemKind::DeviceKey, key_id, LABEL, seed.as_ref())
        .await?;
    Ok(URL_SAFE_NO_PAD.encode(public_key_for_seed(&seed)))
}

/// Signs `message` with the stored key and returns the base64url signature.
pub async fn sign(store: &SecretStore, key_id: &str, message: &[u8]) -> AppResult<String> {
    validate_key_id(key_id)?;
    let stored = store
        .get(ItemKind::DeviceKey, key_id)
        .await?
        .map(Zeroizing::new)
        .ok_or_else(|| AppError::new(ErrorCode::NotFound, format!("no device key {key_id}")))?;
    let seed: Zeroizing<[u8; SEED_LEN]> =
        Zeroizing::new(stored.as_slice().try_into().map_err(|_| {
            AppError::new(
                ErrorCode::Internal,
                format!("the stored device key {key_id} is not a 32-byte seed"),
            )
        })?);
    Ok(URL_SAFE_NO_PAD.encode(sign_with_seed(&seed, message)))
}

/// Deletes the key. An absent key is Ok.
pub async fn delete(store: &SecretStore, key_id: &str) -> AppResult<()> {
    validate_key_id(key_id)?;
    store.delete(ItemKind::DeviceKey, key_id).await
}
