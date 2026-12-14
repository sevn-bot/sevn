//! Plan 0072 D3 / D3a / D3b, W1.1: profiles and device keys as Secret Service items.
//!
//! Pinned in `src/secret.rs`: items in the default collection carry `app=sevn-app` and
//! `kind=device_key|profile`, plus `key=<key_id>` or `host=<host_id>`; `put` replaces, `get`
//! returns `None` when absent and `KeyringLocked` when the collection is locked (never prompting
//! to unlock), `delete` of an absent item is Ok. Pinned in `src/profiles.rs`: profiles are opaque
//! JSON except `host_id` / `device_key_id` (InvalidInput without them); `delete(host_id)` also
//! deletes that profile's key item. An independent raw D-Bus client checks what was written.

mod support;

use sevn_app::error::ErrorCode;
use sevn_app::secret::{ItemKind, SecretStore};
use sevn_app::{keys, profiles};
use support::secret_service::{key_attributes, profile_attributes, SecretBus, STORE_LOCK};
use support::{expect_code, ids, ok};

async fn store() -> SecretStore {
    ok(SecretStore::connect().await, "SecretStore::connect")
}

async fn bus() -> SecretBus {
    SecretBus::connect()
        .await
        .expect("an independent Secret Service client (run under make test-linux-app)")
}

fn find_profile<'a>(list: &'a [serde_json::Value], host_id: &str) -> Vec<&'a serde_json::Value> {
    list.iter()
        .filter(|profile| profile.get("host_id").and_then(|id| id.as_str()) == Some(host_id))
        .collect()
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "green after W2"]
async fn profiles_roundtrip_in_secret_service() {
    let _shared = STORE_LOCK.read().await;
    let store = store().await;
    let bus = bus().await;
    let (host_id, key_id) = (ids::host_id(), ids::key_id());
    let mut profile = ids::profile(&host_id, &key_id);
    profile["extra"] = serde_json::json!({"nested": [1, 2, {"deep": null}], "flag": true});

    let put = profiles::put(&store, profile.clone()).await;
    let listed = profiles::list(&store).await;
    let items = bus.count(&profile_attributes(&host_id)).await;
    let _ = profiles::delete(&store, &host_id).await;

    ok(put, "profiles::put");
    let listed = ok(listed, "profiles::list");
    assert_eq!(
        find_profile(&listed, &host_id),
        vec![&profile],
        "the profile comes back as the same JSON, unknown fields included"
    );
    assert_eq!(
        items, 1,
        "one Secret Service item app=sevn-app kind=profile host=<host_id>"
    );
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "green after W2"]
async fn profiles_put_replaces_the_same_host() {
    let _shared = STORE_LOCK.read().await;
    let store = store().await;
    let bus = bus().await;
    let (host_id, key_id) = (ids::host_id(), ids::key_id());
    let first = ids::profile(&host_id, &key_id);
    let mut second = first.clone();
    second["name"] = serde_json::json!("renamed");

    let put_first = profiles::put(&store, first).await;
    let put_second = profiles::put(&store, second.clone()).await;
    let listed = profiles::list(&store).await;
    let items = bus.count(&profile_attributes(&host_id)).await;
    let _ = profiles::delete(&store, &host_id).await;

    ok(put_first, "first put");
    ok(put_second, "second put");
    assert_eq!(find_profile(&ok(listed, "list"), &host_id), vec![&second]);
    assert_eq!(items, 1, "a put replaces the item instead of adding one");
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "green after W2"]
async fn profiles_put_requires_string_host_id_and_device_key_id() {
    let _shared = STORE_LOCK.read().await;
    let store = store().await;
    let key_id = ids::key_id();
    let host_id = ids::host_id();
    let cases = [
        (
            "missing host_id",
            serde_json::json!({"device_key_id": key_id, "name": "x"}),
        ),
        (
            "numeric host_id",
            serde_json::json!({"host_id": 7, "device_key_id": key_id}),
        ),
        (
            "empty host_id",
            serde_json::json!({"host_id": "", "device_key_id": key_id}),
        ),
        (
            "missing device_key_id",
            serde_json::json!({"host_id": host_id, "name": "x"}),
        ),
        (
            "null device_key_id",
            serde_json::json!({"host_id": host_id, "device_key_id": null}),
        ),
        (
            "array",
            serde_json::json!([{"host_id": host_id, "device_key_id": key_id}]),
        ),
        ("string", serde_json::json!("host_id")),
        ("null", serde_json::Value::Null),
    ];
    for (name, profile) in cases {
        match profiles::put(&store, profile).await {
            Err(error) => assert_eq!(error.code, ErrorCode::InvalidInput, "{name}: {error:?}"),
            Ok(()) => panic!("{name}: an invalid profile must be refused"),
        }
    }
    let listed = ok(profiles::list(&store).await, "list");
    assert!(
        find_profile(&listed, &host_id).is_empty(),
        "nothing was stored"
    );
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "green after W2"]
async fn delete_removes_key_and_profile() {
    let _shared = STORE_LOCK.read().await;
    let store = store().await;
    let bus = bus().await;
    let (host_id, key_id) = (ids::host_id(), ids::key_id());
    ok(keys::create(&store, &key_id).await, "keys::create");
    ok(
        profiles::put(&store, ids::profile(&host_id, &key_id)).await,
        "profiles::put",
    );
    let key_items_before = bus.count(&key_attributes(&key_id)).await;

    let deleted = profiles::delete(&store, &host_id).await;
    let listed = profiles::list(&store).await;
    let seed = store.get(ItemKind::DeviceKey, &key_id).await;
    let sign = keys::sign(&store, &key_id, b"after delete").await;
    let key_items = bus.count(&key_attributes(&key_id)).await;
    let profile_items = bus.count(&profile_attributes(&host_id)).await;

    assert_eq!(
        key_items_before, 1,
        "the key item existed before the delete"
    );
    ok(deleted, "profiles::delete");
    assert!(find_profile(&ok(listed, "list"), &host_id).is_empty());
    assert_eq!(ok(seed, "get the key after delete"), None);
    expect_code(sign, ErrorCode::NotFound);
    assert_eq!(key_items, 0, "the key item is gone from the Secret Service");
    assert_eq!(
        profile_items, 0,
        "the profile item is gone from the Secret Service"
    );
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "green after W2"]
async fn deleting_one_profile_keeps_the_others() {
    let _shared = STORE_LOCK.read().await;
    let store = store().await;
    let (gone, kept) = (ids::host_id(), ids::host_id());
    let (gone_key, kept_key) = (ids::key_id(), ids::key_id());
    ok(keys::create(&store, &gone_key).await, "create gone key");
    ok(keys::create(&store, &kept_key).await, "create kept key");
    ok(
        profiles::put(&store, ids::profile(&gone, &gone_key)).await,
        "put gone",
    );
    ok(
        profiles::put(&store, ids::profile(&kept, &kept_key)).await,
        "put kept",
    );

    let deleted = profiles::delete(&store, &gone).await;
    let listed = profiles::list(&store).await;
    let kept_seed = store.get(ItemKind::DeviceKey, &kept_key).await;
    let _ = profiles::delete(&store, &kept).await;

    ok(deleted, "delete");
    let listed = ok(listed, "list");
    assert!(find_profile(&listed, &gone).is_empty());
    assert_eq!(find_profile(&listed, &kept).len(), 1);
    assert!(
        ok(kept_seed, "get kept key").is_some(),
        "another host's key survives"
    );
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "green after W2"]
async fn store_items_carry_the_d3a_attributes() {
    let _shared = STORE_LOCK.read().await;
    let store = store().await;
    let bus = bus().await;
    let (key_id, host_id) = (ids::key_id(), ids::host_id());

    let put_key = store
        .put(ItemKind::DeviceKey, &key_id, "sevn device key", &[1; 32])
        .await;
    let put_profile = store
        .put(ItemKind::Profile, &host_id, "sevn host profile", b"{}")
        .await;
    let key_items = bus.count(&key_attributes(&key_id)).await;
    let profile_items = bus.count(&profile_attributes(&host_id)).await;
    let wrong_kind = bus
        .count(&[("app", "sevn-app"), ("kind", "profile"), ("key", &key_id)])
        .await;
    let crossed = store.get(ItemKind::Profile, &key_id).await;
    let _ = store.delete(ItemKind::DeviceKey, &key_id).await;
    let _ = store.delete(ItemKind::Profile, &host_id).await;

    ok(put_key, "put a device key");
    ok(put_profile, "put a profile");
    assert_eq!(key_items, 1, "app=sevn-app kind=device_key key=<key_id>");
    assert_eq!(profile_items, 1, "app=sevn-app kind=profile host=<host_id>");
    assert_eq!(wrong_kind, 0, "a key item is not a profile item");
    assert_eq!(
        ok(crossed, "get with the other kind"),
        None,
        "kinds do not mix"
    );
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "green after W2"]
async fn store_put_replaces_and_get_returns_exact_bytes() {
    let _shared = STORE_LOCK.read().await;
    let store = store().await;
    let bus = bus().await;
    let key_id = ids::key_id();
    let every_byte: Vec<u8> = (0..=255).collect();

    let first = store
        .put(ItemKind::DeviceKey, &key_id, "sevn device key", &[9; 32])
        .await;
    let second = store
        .put(ItemKind::DeviceKey, &key_id, "sevn device key", &every_byte)
        .await;
    let got = store.get(ItemKind::DeviceKey, &key_id).await;
    let items = bus.count(&key_attributes(&key_id)).await;
    let _ = store.delete(ItemKind::DeviceKey, &key_id).await;

    ok(first, "first put");
    ok(second, "second put");
    assert_eq!(
        ok(got, "get"),
        Some(every_byte),
        "binary secrets survive, NUL and 0xff included"
    );
    assert_eq!(items, 1, "put replaces");
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "green after W2"]
async fn store_absent_items_are_none_and_delete_is_ok() {
    let _shared = STORE_LOCK.read().await;
    let store = store().await;
    let key_id = ids::key_id();
    let host_id = ids::host_id();
    assert_eq!(
        ok(store.get(ItemKind::DeviceKey, &key_id).await, "get key"),
        None
    );
    assert_eq!(
        ok(store.get(ItemKind::Profile, &host_id).await, "get profile"),
        None
    );
    ok(
        store.delete(ItemKind::DeviceKey, &key_id).await,
        "delete absent key",
    );
    ok(
        store.delete(ItemKind::Profile, &host_id).await,
        "delete absent profile",
    );
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "green after W2"]
async fn store_list_returns_only_the_requested_kind() {
    let _shared = STORE_LOCK.read().await;
    let store = store().await;
    let (key_id, host_id) = (ids::key_id(), ids::host_id());
    let put_key = store
        .put(ItemKind::DeviceKey, &key_id, "sevn device key", &[3; 32])
        .await;
    let put_profile = store
        .put(
            ItemKind::Profile,
            &host_id,
            "sevn host profile",
            b"{\"a\":1}",
        )
        .await;
    let keys_listed = store.list(ItemKind::DeviceKey).await;
    let profiles_listed = store.list(ItemKind::Profile).await;
    let _ = store.delete(ItemKind::DeviceKey, &key_id).await;
    let _ = store.delete(ItemKind::Profile, &host_id).await;

    ok(put_key, "put key");
    ok(put_profile, "put profile");
    let keys_listed = ok(keys_listed, "list keys");
    let profiles_listed = ok(profiles_listed, "list profiles");
    assert!(keys_listed.contains(&(key_id.clone(), vec![3; 32])));
    assert!(!keys_listed.iter().any(|(id, _)| id == &host_id));
    assert!(profiles_listed.contains(&(host_id.clone(), b"{\"a\":1}".to_vec())));
    assert!(!profiles_listed.iter().any(|(id, _)| id == &key_id));
}

const TEMP_PASSWORD: &[u8] = b"sevn-test-only-collection-password";

/// Unmarked: proves the harness can lock and unlock a collection without a prompt, so the
/// locked test below fails only on product behaviour.
#[tokio::test(flavor = "multi_thread")]
async fn harness_locks_and_unlocks_a_throwaway_collection() {
    let _shared = STORE_LOCK.read().await;
    let bus = bus().await;
    let temp = bus
        .create_collection("sevn test (harness)", TEMP_PASSWORD)
        .await
        .expect("create a throwaway collection");
    let fresh = bus.is_locked(&temp.as_ref()).await;
    let locked = bus.lock(&temp.as_ref()).await;
    let after_lock = bus.is_locked(&temp.as_ref()).await;
    let unlocked = bus
        .unlock_with_password(&temp.as_ref(), TEMP_PASSWORD)
        .await;
    let after_unlock = bus.is_locked(&temp.as_ref()).await;
    let deleted = bus.delete_collection(&temp.as_ref()).await;
    assert!(
        !fresh.expect("Locked property"),
        "a new collection starts unlocked"
    );
    locked.expect("Lock");
    assert!(after_lock.expect("Locked property"));
    unlocked.expect("UnlockWithMasterPassword");
    assert!(!after_unlock.expect("Locked property"));
    deleted.expect("Delete");
    assert_eq!(
        bus.count(&[("app", "sevn-app"), ("kind", "nothing-here")])
            .await,
        0,
        "SearchItems works"
    );
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "green after W2"]
async fn locked_collection_returns_keyring_locked() {
    // Re-points the default alias at a throwaway collection, so the shared login keyring is
    // never locked; every product call runs before the cleanup, every assertion after it.
    let _exclusive = STORE_LOCK.write().await;
    let bus = bus().await;
    let previous = bus.read_alias("default").await.expect("ReadAlias default");
    let temp = bus
        .create_collection("sevn test (locked)", TEMP_PASSWORD)
        .await
        .expect("create a throwaway collection");
    bus.set_alias("default", &temp.as_ref())
        .await
        .expect("point the default alias at the throwaway collection");

    let key_id = ids::key_id();
    let store = SecretStore::connect().await;
    let mut steps = Vec::new();
    if let Ok(store) = &store {
        steps.push((
            "put",
            store
                .put(ItemKind::DeviceKey, &key_id, "sevn device key", &[5; 32])
                .await
                .map(|()| None),
        ));
        bus.lock(&temp.as_ref())
            .await
            .expect("lock the throwaway collection");
        steps.push(("locked get", store.get(ItemKind::DeviceKey, &key_id).await));
        steps.push((
            "locked sign",
            keys::sign(store, &key_id, b"m")
                .await
                .map(|sig| Some(sig.into_bytes())),
        ));
        steps.push((
            "locked profiles list",
            profiles::list(store).await.map(|_| None),
        ));
    }
    let still_locked = bus.is_locked(&temp.as_ref()).await;
    let unlocked = bus
        .unlock_with_password(&temp.as_ref(), TEMP_PASSWORD)
        .await;
    if let Ok(store) = &store {
        steps.push((
            "get after unlock",
            store.get(ItemKind::DeviceKey, &key_id).await,
        ));
    }
    let restored = bus.set_alias("default", &previous.as_ref()).await;
    let _ = bus.delete_collection(&temp.as_ref()).await;

    restored.expect("restore the default alias");
    let _store = ok(store, "SecretStore::connect");
    let mut steps = steps.into_iter();
    let (_, put) = steps.next().expect("put ran");
    ok(put, "put into the unlocked collection");
    let (_, get) = steps.next().expect("locked get ran");
    let error = expect_code(get, ErrorCode::KeyringLocked);
    assert_eq!(
        serde_json::to_value(&error).expect("serialise"),
        serde_json::json!({"code": "keyring_locked", "message": error.message}),
        "the IPC error shape the web adapter maps to KeyringLocked"
    );
    let (_, sign) = steps.next().expect("locked sign ran");
    expect_code(sign, ErrorCode::KeyringLocked);
    let (_, list) = steps.next().expect("locked list ran");
    expect_code(list, ErrorCode::KeyringLocked);
    assert!(
        still_locked.expect("read the Locked property"),
        "the store never unlocks the collection itself (no prompt from a background call)"
    );
    unlocked.expect("unlock the throwaway collection");
    let (_, after) = steps.next().expect("get after unlock ran");
    assert_eq!(
        ok(after, "get after unlock"),
        Some(vec![5; 32]),
        "nothing is cached across the lock"
    );
}
