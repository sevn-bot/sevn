//! The Secret Service store: device keys and host profiles (plan 0072 D3, D3a, D3b).
//!
//! Every item carries `app=sevn-app` and `kind=device_key|profile`; key items add
//! `key=<key_id>`, profile items add `host=<host_id>`. Items live in the collection behind the
//! `default` alias (the login keyring), looked up on every call so a re-pointed alias or a
//! lock is seen at once.
//!
//! The store never unlocks anything: unlocking pops a desktop prompt, which a background call
//! must not do. A locked collection is `KeyringLocked`, and the UI asks the user to unlock it.

use std::collections::HashMap;

use secret_service::{Collection, EncryptionType, SecretService};

use crate::error::{AppError, AppResult, ErrorCode};

const APP: &str = "sevn-app";
const CONTENT_TYPE: &str = "application/octet-stream";
/// The D-Bus error gnome-keyring and KeePassXC return for a locked object.
const IS_LOCKED: &str = "org.freedesktop.Secret.Error.IsLocked";

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ItemKind {
    DeviceKey,
    Profile,
}

impl ItemKind {
    /// The `kind` attribute value.
    fn kind(self) -> &'static str {
        match self {
            Self::DeviceKey => "device_key",
            Self::Profile => "profile",
        }
    }

    /// The attribute that names one item of this kind.
    fn id_attribute(self) -> &'static str {
        match self {
            Self::DeviceKey => "key",
            Self::Profile => "host",
        }
    }
}

/// A Secret Service session (one D-Bus connection, an encrypted transfer session).
pub struct SecretStore {
    service: SecretService<'static>,
}

impl SecretStore {
    /// Connects to the session bus Secret Service. `KeyringUnavailable` when none answers.
    pub async fn connect() -> AppResult<Self> {
        let service = SecretService::connect(EncryptionType::Dh)
            .await
            .map_err(|error| {
                AppError::new(
                    ErrorCode::KeyringUnavailable,
                    format!("no Secret Service on the session bus: {error}"),
                )
            })?;
        Ok(Self { service })
    }

    /// Stores `secret`, replacing any item of this kind and id.
    pub async fn put(&self, kind: ItemKind, id: &str, label: &str, secret: &[u8]) -> AppResult<()> {
        let collection = self.unlocked_collection().await?;
        collection
            .create_item(
                label,
                attributes(kind, Some(id)),
                secret,
                true,
                CONTENT_TYPE,
            )
            .await
            .map_err(store_error)?;
        Ok(())
    }

    /// The secret of this kind and id; `None` when absent, `KeyringLocked` when locked.
    pub async fn get(&self, kind: ItemKind, id: &str) -> AppResult<Option<Vec<u8>>> {
        let collection = self.unlocked_collection().await?;
        let items = collection
            .search_items(attributes(kind, Some(id)))
            .await
            .map_err(store_error)?;
        match items.first() {
            Some(item) => unless_gone(item.get_secret().await),
            None => Ok(None),
        }
    }

    /// Deletes every item of this kind and id. An absent item is Ok.
    pub async fn delete(&self, kind: ItemKind, id: &str) -> AppResult<()> {
        let collection = self.unlocked_collection().await?;
        let items = collection
            .search_items(attributes(kind, Some(id)))
            .await
            .map_err(store_error)?;
        for item in &items {
            unless_gone(item.delete().await)?;
        }
        Ok(())
    }

    /// Every item of this kind as `(id, secret)`.
    pub async fn list(&self, kind: ItemKind) -> AppResult<Vec<(String, Vec<u8>)>> {
        let collection = self.unlocked_collection().await?;
        let items = collection
            .search_items(attributes(kind, None))
            .await
            .map_err(store_error)?;
        let mut out = Vec::with_capacity(items.len());
        for item in &items {
            // Another client may delete an item between the search and these reads.
            let Some(found) = unless_gone(item.get_attributes().await)? else {
                continue;
            };
            let Some(id) = found.get(kind.id_attribute()) else {
                continue;
            };
            let Some(secret) = unless_gone(item.get_secret().await)? else {
                continue;
            };
            out.push((id.clone(), secret));
        }
        Ok(out)
    }

    /// The `default` collection, refused with `KeyringLocked` while it is locked.
    async fn unlocked_collection(&self) -> AppResult<Collection<'_>> {
        let collection =
            self.service
                .get_default_collection()
                .await
                .map_err(|error| match error {
                    secret_service::Error::NoResult => AppError::new(
                        ErrorCode::KeyringUnavailable,
                        "the Secret Service has no default keyring; create a login keyring first",
                    ),
                    other => store_error(other),
                })?;
        if collection.is_locked().await.map_err(store_error)? {
            return Err(locked());
        }
        Ok(collection)
    }
}

fn attributes(kind: ItemKind, id: Option<&str>) -> HashMap<&str, &str> {
    let mut attributes = HashMap::from([("app", APP), ("kind", kind.kind())]);
    if let Some(id) = id {
        attributes.insert(kind.id_attribute(), id);
    }
    attributes
}

fn locked() -> AppError {
    AppError::new(
        ErrorCode::KeyringLocked,
        "the login keyring is locked: unlock it and try again",
    )
}

/// `None` when the item was deleted after it was found; other failures map to command errors.
fn unless_gone<T>(result: Result<T, secret_service::Error>) -> AppResult<Option<T>> {
    match result {
        Ok(value) => Ok(Some(value)),
        Err(error) if is_gone(&error) => Ok(None),
        Err(error) => Err(store_error(error)),
    }
}

/// Whether the failure says the object no longer exists on the bus. zbus reports standard
/// D-Bus error names as `fdo::Error` (bare, or boxed in `zbus::Error::FDO`), others by name.
fn is_gone(error: &secret_service::Error) -> bool {
    use secret_service::Error;
    use zbus::fdo::Error as Fdo;
    let gone_fdo = |fdo: &Fdo| {
        matches!(
            fdo,
            Fdo::UnknownMethod(_) | Fdo::UnknownObject(_) | Fdo::UnknownInterface(_)
        )
    };
    match error {
        Error::ZbusFdo(fdo) => gone_fdo(fdo) || matches!(fdo, Fdo::ZBus(inner) if gone_zbus(inner)),
        Error::Zbus(inner) => gone_zbus(inner),
        _ => false,
    }
}

fn gone_zbus(error: &zbus::Error) -> bool {
    match error {
        zbus::Error::FDO(fdo) => matches!(
            **fdo,
            zbus::fdo::Error::UnknownMethod(_)
                | zbus::fdo::Error::UnknownObject(_)
                | zbus::fdo::Error::UnknownInterface(_)
        ),
        zbus::Error::MethodError(name, _, _) => {
            name.as_str() == "org.freedesktop.Secret.Error.NoSuchObject"
        }
        _ => false,
    }
}

/// Maps a Secret Service failure to a command error. Messages name the failure, never a secret.
fn store_error(error: secret_service::Error) -> AppError {
    use secret_service::Error;
    match error {
        Error::Locked | Error::Prompt | Error::PromptDisconnected => locked(),
        Error::Unavailable => AppError::new(
            ErrorCode::KeyringUnavailable,
            "no Secret Service on the session bus",
        ),
        Error::Zbus(zbus::Error::MethodError(name, _, _)) if name.as_str() == IS_LOCKED => locked(),
        Error::ZbusFdo(zbus::fdo::Error::ZBus(zbus::Error::MethodError(name, _, _)))
            if name.as_str() == IS_LOCKED =>
        {
            locked()
        }
        other => AppError::new(
            ErrorCode::Internal,
            format!("Secret Service call failed: {other}"),
        ),
    }
}
