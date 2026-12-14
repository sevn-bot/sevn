//! Plan 0072 D3 / D3a, W1.1: Ed25519 device keys signed in Rust, the seed kept in the Secret
//! Service. The handshake bytes must match `contracts/vectors/handshake_ws.json` (plan 0055).
//!
//! Pinned in `src/keys.rs`: `KEY_ID_PREFIX = "dk_"`, `validate_key_id` (InvalidInput unless
//! `dk_[a-z2-7]{26}`), `sign_with_seed` / `public_key_for_seed` (pure), `create` (base64url
//! pubkey), `sign` (base64url signature; NotFound if absent), `delete`. The seed is stored raw
//! (32 bytes) under `SecretStore::put(ItemKind::DeviceKey, key_id, …)`.

mod support;

use sevn_app::error::ErrorCode;
use sevn_app::keys;
use sevn_app::secret::{ItemKind, SecretStore};
use support::secret_service::STORE_LOCK;
use support::vectors::{self, b64u, unb64u};
use support::{expect_code, ids, ok};

async fn store() -> SecretStore {
    ok(SecretStore::connect().await, "SecretStore::connect")
}

#[test]
fn key_id_prefix_is_dk() {
    assert_eq!(keys::KEY_ID_PREFIX, "dk_");
}

#[test]
#[ignore = "green after W2"]
fn public_key_for_seed_matches_vector_pubkey() {
    let vectors = vectors::load();
    let public = keys::public_key_for_seed(&vectors.device_seed());
    assert_eq!(b64u(&public), vectors.device.pubkey);
}

#[test]
#[ignore = "green after W2"]
fn sign_with_seed_matches_handshake_vectors() {
    let vectors = vectors::load();
    let seed = vectors.device_seed();
    assert!(!vectors.cases.is_empty(), "the vector file has cases");
    for case in &vectors.cases {
        let signature = keys::sign_with_seed(&seed, &case.auth_message());
        assert_eq!(b64u(&signature), case.device_sig, "case {}", case.name);
    }
}

#[test]
#[ignore = "green after W2"]
fn sign_with_seed_is_deterministic_and_message_bound() {
    let seed = vectors::load().device_seed();
    let first = keys::sign_with_seed(&seed, b"sevn-v1|auth|ws|one");
    let again = keys::sign_with_seed(&seed, b"sevn-v1|auth|ws|one");
    let other = keys::sign_with_seed(&seed, b"sevn-v1|auth|ws|two");
    let empty = keys::sign_with_seed(&seed, b"");
    assert_eq!(
        first, again,
        "Ed25519 (RFC 8032) signatures are deterministic"
    );
    assert_ne!(first, other);
    assert_ne!(
        empty, [0_u8; 64],
        "an empty message still gets a real signature"
    );
}

#[test]
#[ignore = "green after W2"]
fn validate_key_id_accepts_dk_and_26_base32_chars() {
    let valid = [
        "dk_abcdefghijklmnopqrstuvwxyz".to_owned(),
        "dk_234567abcdefghijklmnopqr".to_owned(),
        "dk_aaaaaaaaaaaaaaaaaaaaaaaaaa".to_owned(),
        ids::key_id(),
    ];
    for key_id in valid {
        assert_eq!(key_id.len(), 29);
        ok(
            keys::validate_key_id(&key_id),
            &format!("validate {key_id:?}"),
        );
    }
}

#[test]
#[ignore = "green after W2"]
fn validate_key_id_rejects_malformed_ids() {
    let token = "abcdefghijklmnopqrstuvwxyz";
    let invalid = [
        String::new(),
        "dk_".to_owned(),
        token.to_owned(),
        format!("dk_{}", &token[..25]),
        format!("dk_{token}a"),
        format!("DK_{token}"),
        format!("pk_{token}"),
        format!("dk-{token}"),
        format!("dk_{}", token.to_uppercase()),
        "dk_abcdefghijklmnopqrstuvwx01".to_owned(),
        "dk_abcdefghijklmnopqrstuvwx89".to_owned(),
        "dk_abcdefghijklmnopqrstuvwxy=".to_owned(),
        "dk_abcdefghijklmnopqrstuvwxy ".to_owned(),
        " dk_abcdefghijklmnopqrstuvwxy".to_owned(),
        "dk_../../../../../etc/passwd".to_owned(),
        "dk_abcdefghijklmnopqrstuvwxé".to_owned(),
        format!("dk_{token}\n"),
        format!("host_{token}"),
    ];
    for key_id in invalid {
        match keys::validate_key_id(&key_id) {
            Err(error) => assert_eq!(error.code, ErrorCode::InvalidInput, "{key_id:?}: {error:?}"),
            Ok(()) => panic!("{key_id:?} must be rejected"),
        }
    }
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "green after W2"]
async fn keys_sign_matches_handshake_vectors() {
    let _shared = STORE_LOCK.read().await;
    let vectors = vectors::load();
    let store = store().await;
    let key_id = ids::key_id();
    ok(
        store
            .put(
                ItemKind::DeviceKey,
                &key_id,
                "sevn test vector device key",
                &vectors.device_seed(),
            )
            .await,
        "put the vector seed",
    );
    let mut signatures = Vec::new();
    for case in &vectors.cases {
        signatures.push((
            case,
            keys::sign(&store, &key_id, &case.auth_message()).await,
        ));
    }
    let _ = keys::delete(&store, &key_id).await;
    for (case, signature) in signatures {
        assert_eq!(
            ok(signature, &format!("keys::sign for case {}", case.name)),
            case.device_sig,
            "case {}",
            case.name
        );
    }
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "green after W2"]
async fn create_returns_base64url_pubkey_of_the_stored_seed() {
    let _shared = STORE_LOCK.read().await;
    let store = store().await;
    let key_id = ids::key_id();
    let created = keys::create(&store, &key_id).await;
    let seed = store.get(ItemKind::DeviceKey, &key_id).await;
    let _ = keys::delete(&store, &key_id).await;

    let pubkey = ok(created, "keys::create");
    assert!(!pubkey.contains('='), "base64url without padding: {pubkey}");
    let public = unb64u(&pubkey);
    assert_eq!(public.len(), 32, "an Ed25519 public key is 32 bytes");
    let seed = ok(seed, "read the created seed").expect("create stores the seed");
    let seed: [u8; 32] = seed
        .try_into()
        .expect("the stored seed is exactly 32 bytes");
    assert_eq!(keys::public_key_for_seed(&seed).to_vec(), public);
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "green after W2"]
async fn created_key_signs_verifiably() {
    let _shared = STORE_LOCK.read().await;
    let store = store().await;
    let key_id = ids::key_id();
    let message = b"sevn-v1|auth|ws|created-key";
    let pubkey = keys::create(&store, &key_id).await;
    let signature = keys::sign(&store, &key_id, message).await;
    let seed = store.get(ItemKind::DeviceKey, &key_id).await;
    let _ = keys::delete(&store, &key_id).await;

    let pubkey = ok(pubkey, "keys::create");
    let signature = unb64u(&ok(signature, "keys::sign"));
    assert_eq!(signature.len(), 64);
    let seed: [u8; 32] = ok(seed, "read the seed")
        .expect("seed present")
        .try_into()
        .expect("32-byte seed");
    assert_eq!(b64u(&keys::public_key_for_seed(&seed)), pubkey);
    assert_eq!(keys::sign_with_seed(&seed, message).to_vec(), signature);
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "green after W2"]
async fn each_key_id_gets_its_own_key() {
    let _shared = STORE_LOCK.read().await;
    let store = store().await;
    let (first, second) = (ids::key_id(), ids::key_id());
    let a = keys::create(&store, &first).await;
    let b = keys::create(&store, &second).await;
    let _ = keys::delete(&store, &first).await;
    let _ = keys::delete(&store, &second).await;
    assert_ne!(ok(a, "create first"), ok(b, "create second"));
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "green after W2"]
async fn key_commands_reject_invalid_key_ids() {
    let _shared = STORE_LOCK.read().await;
    let store = store().await;
    for key_id in [
        "",
        "dk_short",
        "../dk_abcdefghijklmnopqrstuvwxyz",
        "DK_ABCDEFGHIJKLMNOPQRSTUVWXYZ",
    ] {
        expect_code(keys::create(&store, key_id).await, ErrorCode::InvalidInput);
        expect_code(
            keys::sign(&store, key_id, b"m").await,
            ErrorCode::InvalidInput,
        );
        expect_code(keys::delete(&store, key_id).await, ErrorCode::InvalidInput);
    }
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "green after W2"]
async fn sign_with_a_missing_key_is_not_found() {
    let _shared = STORE_LOCK.read().await;
    let store = store().await;
    let key_id = ids::key_id();
    expect_code(keys::sign(&store, &key_id, b"m").await, ErrorCode::NotFound);
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "green after W2"]
async fn delete_removes_the_key_and_is_idempotent() {
    let _shared = STORE_LOCK.read().await;
    let store = store().await;
    let key_id = ids::key_id();
    ok(keys::create(&store, &key_id).await, "keys::create");
    ok(keys::delete(&store, &key_id).await, "keys::delete");
    let after = store.get(ItemKind::DeviceKey, &key_id).await;
    let sign = keys::sign(&store, &key_id, b"m").await;
    let again = keys::delete(&store, &key_id).await;
    assert_eq!(ok(after, "get after delete"), None, "the seed item is gone");
    expect_code(sign, ErrorCode::NotFound);
    ok(again, "deleting an absent key is Ok");
}
