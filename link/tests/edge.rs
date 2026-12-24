//! Plan 0080 W1.2 — edge host socket (signed hello + reconnect) and TURN credentials.

use ed25519_dalek::{Signature, SigningKey, Verifier, VerifyingKey};
use futures_util::{SinkExt, StreamExt};
use serde_json::{Value, json};
use sevn_link::signal::edge::{EdgeHostClient, EdgeHostConfig, sign_host_hello};
use sevn_link::turn::TurnCredentials;
use sevn_link_proto::handshake::host_hello_message;
use tokio::net::TcpListener;
use tokio::sync::mpsc;
use tokio_tungstenite::accept_async;
use tokio_tungstenite::tungstenite::Message;

fn b64u_decode(text: &str) -> Vec<u8> {
    sevn_link::handshake::b64u_decode(text).expect("b64u")
}

#[test]
fn turn_credentials_used_for_remote() {
    let response = json!({
        "urls": [
            "turn:turn.example:3478?transport=udp",
            "turn:turn.example:3478?transport=tcp",
            "turns:turn.example:443?transport=tcp"
        ],
        "username": "1893456000:host_mac:dev_phone",
        "credential": "fixture-credential",
        "ttl": 3600
    });
    let creds = TurnCredentials::from_json(&response).expect("credentials");
    assert_eq!(creds.username, "1893456000:host_mac:dev_phone");
    assert!(creds.username.starts_with("1893456000:host_mac:"));
    assert_eq!(creds.ttl, 3600);
    let endpoints = creds.endpoints();
    assert_eq!(endpoints.len(), 3);
    assert!(endpoints.iter().any(|e| e.udp()));
    assert!(endpoints.iter().any(|e| e.tls() && e.port == 443));
    let ice = creds.ice_servers_json();
    assert_eq!(ice[0]["username"], "1893456000:host_mac:dev_phone");
    assert_eq!(ice[0]["credential"], "fixture-credential");
    assert_eq!(creds.relay_policy(), "relay");
    assert!(TurnCredentials::from_json(&json!({"username": ""})).is_err());
    assert!(TurnCredentials::from_json(&json!({"urls": []})).is_err());
}

#[tokio::test]
async fn edge_client_reconnects_and_signs_hello() {
    let seed = [23u8; 32];
    let verifying = VerifyingKey::from(&SigningKey::from_bytes(&seed));
    let listener = TcpListener::bind("127.0.0.1:0").await.expect("bind");
    let addr = listener.local_addr().expect("addr");
    let (hello_tx, mut hello_rx) = mpsc::unbounded_channel::<Value>();

    let server = tokio::spawn(async move {
        for _ in 0..2 {
            let (stream, _) = listener.accept().await.expect("accept");
            let mut ws = accept_async(stream).await.expect("ws accept");
            let first = ws.next().await.expect("hello").expect("text");
            let Message::Text(text) = first else {
                panic!("expected text hello");
            };
            let hello: Value = serde_json::from_str(&text).expect("hello json");
            hello_tx.send(hello).expect("send hello");
            ws.send(Message::Text(json!({"t": "hello.ok"}).to_string().into()))
                .await
                .expect("ack");
            // Close after a beat so the client reconnects.
            tokio::time::sleep(std::time::Duration::from_millis(30)).await;
            let _ = ws.close(None).await;
        }
    });

    let config = EdgeHostConfig {
        edge_url: format!("ws://{addr}"),
        host_id: "host_mac".into(),
        host_seed: seed,
        backoff_min_ms: 20,
        backoff_max_ms: 80,
    };
    let client = EdgeHostClient::new(config);
    let task = tokio::spawn(async move {
        let _ = client.run(|_frame| None).await;
    });

    let first = tokio::time::timeout(std::time::Duration::from_secs(3), hello_rx.recv())
        .await
        .expect("first hello timeout")
        .expect("first hello");
    assert_eq!(first["t"], "hello");
    assert_eq!(first["host_id"], "host_mac");
    let ts = first["ts"].as_i64().expect("ts");
    let sig_bytes = b64u_decode(first["sig"].as_str().expect("sig"));
    let sig = Signature::from_slice(&sig_bytes).expect("sig bytes");
    verifying
        .verify(&host_hello_message("host_mac", ts), &sig)
        .expect("hello verifies with host key");
    // The public helper produces the same canonical signature.
    assert_eq!(
        sign_host_hello("host_mac", &seed, ts).expect("sign"),
        first["sig"].as_str().unwrap()
    );

    let second = tokio::time::timeout(std::time::Duration::from_secs(3), hello_rx.recv())
        .await
        .expect("reconnect timeout")
        .expect("second hello");
    assert_eq!(second["t"], "hello");
    assert_eq!(second["host_id"], "host_mac");
    assert!(second["ts"].as_i64().unwrap() >= ts);
    task.abort();
    server.abort();
}

#[tokio::test]
async fn edge_host_runtime_reconnects_and_signs_hello() {
    use sevn_link::config::EdgeConfig;
    use sevn_link::edge_host::{EdgeEvent, run_edge_socket};

    let seed = [31_u8; 32];
    let verifying = VerifyingKey::from(&SigningKey::from_bytes(&seed));
    let listener = TcpListener::bind("127.0.0.1:0").await.expect("bind");
    let addr = listener.local_addr().expect("addr");
    let (hello_tx, mut hello_rx) = mpsc::unbounded_channel::<Value>();
    let server = tokio::spawn(async move {
        for _ in 0..2 {
            let (stream, _) = listener.accept().await.expect("accept");
            let mut ws = accept_async(stream).await.expect("ws accept");
            let first = ws.next().await.expect("hello").expect("text");
            let Message::Text(text) = first else {
                panic!("expected text hello");
            };
            let hello: Value = serde_json::from_str(&text).expect("hello json");
            hello_tx.send(hello).expect("hello channel");
            ws.send(Message::Text(json!({"t": "hello.ok"}).to_string().into()))
                .await
                .expect("ack");
            tokio::time::sleep(std::time::Duration::from_millis(30)).await;
            ws.close(None).await.expect("close");
        }
    });
    let (event_tx, mut event_rx) = mpsc::channel::<EdgeEvent>(16);
    let (out_tx, out_rx) = mpsc::unbounded_channel::<Value>();
    let _keep_out = out_tx;
    let task = tokio::spawn(run_edge_socket(
        EdgeConfig {
            url: format!("ws://{addr}"),
            host_id: "host_edge".into(),
            host_seed: seed,
        },
        event_tx,
        out_rx,
    ));
    for expected_ts in 0..2 {
        let hello = tokio::time::timeout(std::time::Duration::from_secs(3), hello_rx.recv())
            .await
            .expect("hello timeout")
            .expect("hello");
        assert_eq!(hello["t"], "hello");
        assert_eq!(hello["host_id"], "host_edge");
        let ts = hello["ts"].as_i64().expect("ts");
        if expected_ts == 1 {
            assert!(ts >= 0);
        }
        let sig_bytes = b64u_decode(hello["sig"].as_str().expect("sig"));
        let sig = Signature::from_slice(&sig_bytes).expect("sig bytes");
        verifying
            .verify(&host_hello_message("host_edge", ts), &sig)
            .expect("hello verifies with host key");
        let event = tokio::time::timeout(std::time::Duration::from_secs(3), event_rx.recv())
            .await
            .expect("event timeout")
            .expect("event");
        eprintln!("EDGE EVENT: {event:?}");
        assert!(matches!(
            event,
            EdgeEvent::Frame(_) | EdgeEvent::Disconnected
        ));
    }
    task.abort();
    server.abort();
}
