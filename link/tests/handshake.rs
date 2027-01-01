//! Plan 0080 W1.2 — DTLS-bound handshake vectors and signer callbacks (green after W3).

use std::str::FromStr;
use std::sync::Mutex;
use std::time::Instant;

use ed25519_dalek::{SigningKey, VerifyingKey};
use rand_core::{OsRng, RngCore};
use serde_json::Value;
use sevn_link::client::HandshakeSigner;
use sevn_link::handshake::{
    CLOSE_UNAUTHORIZED, HandshakeError, answer_challenge, dtls_auth_message,
    dtls_challenge_message, fingerprint_hex, fingerprints_from_rtc, normalize_fingerprint,
    sign_auth, sign_challenge, verify_auth, verify_challenge,
};
use str0m::Rtc;
use str0m::crypto::Fingerprint;

fn vectors() -> Value {
    let text = std::fs::read_to_string(concat!(
        env!("CARGO_MANIFEST_DIR"),
        "/../../../contracts/vectors/handshake.json"
    ))
    .expect("handshake.json");
    serde_json::from_str(&text).expect("json")
}

fn seed(hex_text: &str) -> [u8; 32] {
    let bytes = hex::decode(hex_text).expect("seed hex");
    let mut out = [0u8; 32];
    out.copy_from_slice(&bytes);
    out
}

fn random_bytes() -> [u8; 32] {
    let mut bytes = [0; 32];
    OsRng.fill_bytes(&mut bytes);
    bytes
}

fn pubkey(seed_bytes: &[u8; 32]) -> [u8; 32] {
    VerifyingKey::from(&SigningKey::from_bytes(seed_bytes)).to_bytes()
}

fn b64(text: &str) -> Vec<u8> {
    sevn_link::handshake::b64u_decode(text).expect("b64u")
}

#[test]
fn vectors_rust() {
    let doc = vectors();
    let host_seed = seed(doc["host"]["seed_hex"].as_str().expect("host seed"));
    let device_seed = seed(doc["device"]["seed_hex"].as_str().expect("device seed"));
    let host_pub = pubkey(&host_seed);
    let device_pub = pubkey(&device_seed);
    assert_eq!(
        sevn_link::handshake::b64u_encode(&host_pub),
        doc["host"]["pubkey"].as_str().expect("host pubkey")
    );
    assert_eq!(
        sevn_link::handshake::b64u_encode(&device_pub),
        doc["device"]["pubkey"].as_str().expect("device pubkey")
    );
    let host_fp = doc["host"]["dtls_fp"].as_str().expect("host fp");
    let client_fp = doc["device"]["dtls_fp"].as_str().expect("client fp");
    assert_eq!(
        fingerprint_hex(&hex::decode(doc["host"]["cert_hex"].as_str().unwrap()).unwrap()),
        host_fp
    );
    assert_eq!(
        fingerprint_hex(&hex::decode(doc["device"]["cert_hex"].as_str().unwrap()).unwrap()),
        client_fp
    );
    let cases = doc["cases"].as_array().expect("cases");
    assert!(cases.len() >= 3);
    for case in cases {
        let nonce = b64(case["nonce"].as_str().unwrap());
        assert_eq!(nonce.len(), 32);
        let chal = dtls_challenge_message(&nonce, client_fp, host_fp).expect("chal");
        let auth = dtls_auth_message(&nonce, host_fp, client_fp).expect("auth");
        assert_eq!(
            hex::encode(&chal),
            case["challenge_message_hex"].as_str().unwrap()
        );
        assert_eq!(
            hex::encode(&auth),
            case["auth_message_hex"].as_str().unwrap()
        );
        assert_eq!(
            sign_challenge(&host_seed, &nonce, client_fp, host_fp).unwrap(),
            case["host_sig"].as_str().unwrap()
        );
        assert_eq!(
            sign_auth(&device_seed, &nonce, host_fp, client_fp).unwrap(),
            case["device_sig"].as_str().unwrap()
        );
        verify_challenge(
            &host_pub,
            &nonce,
            client_fp,
            host_fp,
            case["host_sig"].as_str().unwrap(),
        )
        .expect("verify host");
        verify_auth(
            &device_pub,
            &nonce,
            host_fp,
            client_fp,
            case["device_sig"].as_str().unwrap(),
        )
        .expect("verify device");
        assert!(matches!(
            verify_challenge(
                &host_pub,
                &nonce,
                "0000000000000000000000000000000000000000000000000000000000000000",
                host_fp,
                case["host_sig"].as_str().unwrap(),
            ),
            Err(HandshakeError::BadSignature)
        ));
    }
    let colon = format!(
        "sha-256 {}",
        host_fp
            .as_bytes()
            .chunks(2)
            .map(|pair| String::from_utf8(pair.to_vec()).unwrap().to_uppercase())
            .collect::<Vec<_>>()
            .join(":")
    );
    assert_eq!(normalize_fingerprint(&colon).unwrap(), host_fp);
}

#[test]
fn fingerprints_taken_from_dtls_stack_not_sdp() {
    // str0m creates its local certificate and fingerprint inside the DTLS stack.
    let mut rtc = Rtc::builder().build(Instant::now());
    let local = rtc.direct_api().local_dtls_fingerprint().clone();
    let from_stack = fingerprint_hex_of(&local);
    let tampered_sdp = Fingerprint::from_str(
        "sha-256 00:00:00:00:00:00:00:00:00:00:00:00:00:00:00:00:00:00:00:00:00:00:00:00:00:00:00:00:00:00:00:00",
    )
    .expect("sdp fingerprint");
    let from_sdp = fingerprint_hex_of(&tampered_sdp);
    assert_ne!(from_stack, from_sdp);

    // The host signs the fingerprint taken from the stack; a client told the SDP value
    // (the malicious-signalling-server swap) rejects with 4001.
    let host_seed = random_bytes();
    let host_pub = pubkey(&host_seed);
    let nonce = random_bytes();
    let sig = sign_challenge(&host_seed, &nonce, &from_stack, &from_sdp).unwrap();
    verify_challenge(&host_pub, &nonce, &from_stack, &from_sdp, &sig).expect("stack fps");
    let rejected = verify_challenge(&host_pub, &nonce, &from_sdp, &from_sdp, &sig).unwrap_err();
    assert!(matches!(rejected, HandshakeError::BadSignature));
    assert_eq!(CLOSE_UNAUTHORIZED, 4001);
    // No SDP string is an input to fingerprints_from_rtc; it reads the DTLS direct API.
    let err = fingerprints_from_rtc(&mut rtc).unwrap_err();
    assert!(matches!(err, HandshakeError::NoRemoteFingerprint));
}

fn fingerprint_hex_of(fp: &Fingerprint) -> String {
    fp.bytes
        .iter()
        .map(|byte| format!("{byte:02x}"))
        .collect::<String>()
}

struct TestSigner {
    device_seed: [u8; 32],
    expected_challenge: Vec<u8>,
    expected_host_sig: Vec<u8>,
    signed: Mutex<Vec<Vec<u8>>>,
    verified: Mutex<Vec<Vec<u8>>>,
}

impl HandshakeSigner for TestSigner {
    fn sign(&self, payload: Vec<u8>) -> Vec<u8> {
        self.signed.lock().unwrap().push(payload.clone());
        let key = SigningKey::from_bytes(&self.device_seed);
        let sig = ed25519_dalek::Signer::sign(&key, &payload);
        sig.to_bytes().to_vec()
    }

    fn verify_host(&self, payload: Vec<u8>, sig: Vec<u8>) -> bool {
        self.verified.lock().unwrap().push(payload.clone());
        payload == self.expected_challenge && sig == self.expected_host_sig
    }
}

#[test]
fn client_mode_handshake_via_signer_callbacks() {
    let device_seed = random_bytes();
    let host_seed = random_bytes();
    let host_pub = pubkey(&host_seed);
    let device_pub = pubkey(&device_seed);
    let nonce = random_bytes();
    let local_fp = "aa".repeat(32);
    let remote_fp = "bb".repeat(32);
    let challenge = dtls_challenge_message(&nonce, &local_fp, &remote_fp).unwrap();
    let host_sig = sign_challenge(&host_seed, &nonce, &local_fp, &remote_fp).unwrap();
    let signer = TestSigner {
        device_seed,
        expected_challenge: challenge.clone(),
        expected_host_sig: b64(&host_sig),
        signed: Mutex::new(Vec::new()),
        verified: Mutex::new(Vec::new()),
    };
    let auth_sig = answer_challenge(&signer, &nonce, &local_fp, &remote_fp, &host_sig)
        .expect("handshake answers");
    assert_eq!(
        signer.verified.lock().unwrap().as_slice(),
        std::slice::from_ref(&challenge)
    );
    let auth_message = dtls_auth_message(&nonce, &remote_fp, &local_fp).unwrap();
    assert_eq!(
        signer.signed.lock().unwrap().as_slice(),
        std::slice::from_ref(&auth_message)
    );
    verify_auth(&device_pub, &nonce, &remote_fp, &local_fp, &auth_sig)
        .expect("device auth verifies");
    assert!(verify_auth(&host_pub, &nonce, &remote_fp, &local_fp, &auth_sig).is_err());

    // A tampered host signature fails before sign() is called.
    let rejecting = TestSigner {
        device_seed,
        expected_challenge: challenge.clone(),
        expected_host_sig: b64(&host_sig),
        signed: Mutex::new(Vec::new()),
        verified: Mutex::new(Vec::new()),
    };
    let bad = sign_challenge(&random_bytes(), &nonce, &local_fp, &remote_fp).unwrap();
    let err = answer_challenge(&rejecting, &nonce, &local_fp, &remote_fp, &bad).unwrap_err();
    assert!(matches!(err, HandshakeError::BadSignature));
    assert_eq!(err.close_code(), 4001);
    assert!(rejecting.signed.lock().unwrap().is_empty());
}
