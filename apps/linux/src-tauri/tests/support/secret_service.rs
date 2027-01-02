//! An independent Secret Service client over raw D-Bus calls (no product code), used to check
//! what the store wrote and to lock a collection. `make test-linux-app` runs the tests on a
//! private `dbus-run-session` bus with `gnome-keyring-daemon --unlock --components=secrets`.

use std::collections::HashMap;

use tokio::sync::RwLock;
use zbus::{Connection, ObjectPath, OwnedObjectPath, OwnedVariant, Variant};

/// Tests that use the store take a read guard; a test that locks or re-points the default
/// collection takes the write guard, so it never runs beside them in the same binary.
pub static STORE_LOCK: RwLock<()> = RwLock::const_new(());

const DEST: &str = "org.freedesktop.secrets";
const ROOT: &str = "/org/freedesktop/secrets";
const SERVICE: &str = "org.freedesktop.Secret.Service";
const COLLECTION: &str = "org.freedesktop.Secret.Collection";
const PROPERTIES: &str = "org.freedesktop.DBus.Properties";
/// gnome-keyring's own interface for creating and unlocking a collection without a prompt.
const GNOME: &str = "org.gnome.keyring.InternalUnsupportedGuiltRiddenInterface";

pub struct SecretBus {
    conn: Connection,
    session: OwnedObjectPath,
}

/// `(session, parameters, value, content_type)`: the Secret Service `Secret` struct.
type Secret<'a> = (ObjectPath<'a>, Vec<u8>, Vec<u8>, &'a str);

impl SecretBus {
    pub async fn connect() -> zbus::Result<Self> {
        let conn = Connection::session().await?;
        let reply = conn
            .call_method(
                Some(DEST),
                ROOT,
                Some(SERVICE),
                "OpenSession",
                &("plain", Variant::from("")),
            )
            .await?;
        let (_output, session): (OwnedVariant, OwnedObjectPath) = reply.body().deserialize()?;
        Ok(Self { conn, session })
    }

    fn secret<'a>(&'a self, value: &[u8]) -> Secret<'a> {
        (
            self.session.as_ref(),
            Vec::new(),
            value.to_vec(),
            "text/plain",
        )
    }

    /// Items whose attributes include every pair in `attributes`: `(unlocked, locked)`.
    pub async fn search(
        &self,
        attributes: &[(&str, &str)],
    ) -> zbus::Result<(Vec<OwnedObjectPath>, Vec<OwnedObjectPath>)> {
        let query: HashMap<&str, &str> = attributes.iter().copied().collect();
        let reply = self
            .conn
            .call_method(Some(DEST), ROOT, Some(SERVICE), "SearchItems", &(query,))
            .await?;
        reply.body().deserialize()
    }

    /// Every item, locked or not, matching `attributes`.
    pub async fn count(&self, attributes: &[(&str, &str)]) -> usize {
        let (unlocked, locked) = self
            .search(attributes)
            .await
            .expect("SearchItems on the Secret Service");
        unlocked.len() + locked.len()
    }

    pub async fn read_alias(&self, name: &str) -> zbus::Result<OwnedObjectPath> {
        let reply = self
            .conn
            .call_method(Some(DEST), ROOT, Some(SERVICE), "ReadAlias", &(name,))
            .await?;
        reply.body().deserialize()
    }

    pub async fn set_alias(&self, name: &str, collection: &ObjectPath<'_>) -> zbus::Result<()> {
        self.conn
            .call_method(
                Some(DEST),
                ROOT,
                Some(SERVICE),
                "SetAlias",
                &(name, collection),
            )
            .await?;
        Ok(())
    }

    /// A new collection protected by `password`, created without a prompt.
    pub async fn create_collection(
        &self,
        label: &str,
        password: &[u8],
    ) -> zbus::Result<OwnedObjectPath> {
        let mut properties: HashMap<&str, Variant<'_>> = HashMap::new();
        properties.insert(
            "org.freedesktop.Secret.Collection.Label",
            Variant::from(label),
        );
        let reply = self
            .conn
            .call_method(
                Some(DEST),
                ROOT,
                Some(GNOME),
                "CreateWithMasterPassword",
                &(properties, self.secret(password)),
            )
            .await?;
        reply.body().deserialize()
    }

    pub async fn lock(&self, collection: &ObjectPath<'_>) -> zbus::Result<()> {
        let reply = self
            .conn
            .call_method(
                Some(DEST),
                ROOT,
                Some(SERVICE),
                "Lock",
                &(vec![collection],),
            )
            .await?;
        let (locked, _prompt): (Vec<OwnedObjectPath>, OwnedObjectPath) =
            reply.body().deserialize()?;
        if locked.iter().any(|path| path.as_ref() == *collection) {
            Ok(())
        } else {
            Err(zbus::Error::Failure(format!("{collection} did not lock")))
        }
    }

    pub async fn unlock_with_password(
        &self,
        collection: &ObjectPath<'_>,
        password: &[u8],
    ) -> zbus::Result<()> {
        self.conn
            .call_method(
                Some(DEST),
                ROOT,
                Some(GNOME),
                "UnlockWithMasterPassword",
                &(collection, self.secret(password)),
            )
            .await?;
        Ok(())
    }

    pub async fn is_locked(&self, collection: &ObjectPath<'_>) -> zbus::Result<bool> {
        let reply = self
            .conn
            .call_method(
                Some(DEST),
                collection,
                Some(PROPERTIES),
                "Get",
                &(COLLECTION, "Locked"),
            )
            .await?;
        let value: OwnedVariant = reply.body().deserialize()?;
        bool::try_from(value)
    }

    pub async fn delete_collection(&self, collection: &ObjectPath<'_>) -> zbus::Result<()> {
        self.conn
            .call_method(Some(DEST), collection, Some(COLLECTION), "Delete", &())
            .await?;
        Ok(())
    }
}

/// The D3a attributes of a device key item.
pub fn key_attributes(key_id: &str) -> [(&str, &str); 3] {
    [("app", "sevn-app"), ("kind", "device_key"), ("key", key_id)]
}

/// The D3a attributes of a profile item.
pub fn profile_attributes(host_id: &str) -> [(&str, &str); 3] {
    [("app", "sevn-app"), ("kind", "profile"), ("host", host_id)]
}
