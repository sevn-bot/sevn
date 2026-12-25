//! Plan 0080 W1.2 — edge host socket (signed hello + reconnect) and TURN credentials.

use ed25519_dalek::{Signature, SigningKey, Verifier, VerifyingKey};
use futures_util::{SinkExt, StreamExt};
use serde_json::{Value, json};
use sevn_link::signal::edge::{EdgeHostClient, EdgeHostConfig, sign_host_hello};
use sevn_link::turn::TurnCredentials;
use sevn_link_proto::handshake::host_hello_message;
use std::net::{IpAddr, Ipv4Addr, SocketAddr};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::{TcpListener, UdpSocket};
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
    let mut last_ts = 0_i64;
    for expected_ts in 0..2 {
        let hello = tokio::time::timeout(std::time::Duration::from_secs(3), hello_rx.recv())
            .await
            .expect("hello timeout")
            .expect("hello");
        assert_eq!(hello["t"], "hello");
        assert_eq!(hello["host_id"], "host_edge");
        let ts = hello["ts"].as_i64().expect("ts");
        if expected_ts == 1 {
            assert!(ts > last_ts, "reconnect hello timestamp must increase");
        }
        last_ts = ts;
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

#[tokio::test]
async fn edge_host_rejections_back_off_without_timestamp_creep() {
    use sevn_link::config::EdgeConfig;
    use sevn_link::edge_host::run_edge_socket;
    use sevn_link::signal::edge::unix_now;
    use tokio_tungstenite::tungstenite::protocol::CloseFrame;
    use tokio_tungstenite::tungstenite::protocol::frame::coding::CloseCode;

    let seed = [47_u8; 32];
    let listener = TcpListener::bind("127.0.0.1:0").await.expect("bind");
    let addr = listener.local_addr().expect("addr");
    let (hello_tx, mut hello_rx) = mpsc::unbounded_channel::<(usize, Value)>();
    let server = tokio::spawn(async move {
        for attempt in 0..4 {
            let (stream, _) = listener.accept().await.expect("accept");
            let mut ws = accept_async(stream).await.expect("ws accept");
            let first = ws.next().await.expect("hello").expect("text");
            let Message::Text(text) = first else {
                panic!("expected text hello");
            };
            let hello: Value = serde_json::from_str(&text).expect("hello json");
            hello_tx.send((attempt, hello)).expect("hello channel");
            if attempt < 3 {
                // A rejected host hello is a clean WebSocket close (the edge closes with 4001).
                ws.close(Some(CloseFrame {
                    code: CloseCode::Library(4001),
                    reason: "unauthorized".into(),
                }))
                .await
                .expect("reject close");
            } else {
                ws.send(Message::Text(json!({"t": "hello.ok"}).to_string().into()))
                    .await
                    .expect("ack");
                tokio::time::sleep(std::time::Duration::from_millis(50)).await;
                ws.close(None).await.expect("close");
            }
        }
    });
    let (event_tx, _event_rx) = mpsc::channel::<sevn_link::edge_host::EdgeEvent>(16);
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
    let mut first_at = None;
    let mut fourth_at = None;
    let mut timestamps = Vec::new();
    for _ in 0..4 {
        let (attempt, hello) =
            tokio::time::timeout(tokio::time::Duration::from_secs(5), hello_rx.recv())
                .await
                .expect("hello timeout")
                .expect("hello");
        let now = std::time::Instant::now();
        if attempt == 0 {
            first_at = Some(now);
        }
        if attempt == 3 {
            fourth_at = Some(now);
        }
        assert_eq!(hello["t"], "hello");
        timestamps.push(hello["ts"].as_i64().expect("ts"));
    }
    let elapsed = fourth_at.expect("fourth") - first_at.expect("first");
    assert!(
        elapsed >= tokio::time::Duration::from_millis(1000),
        "rejected hellos must grow backoff, took {elapsed:?}"
    );
    let wall = unix_now();
    for ts in timestamps {
        assert!(
            ts <= wall + 1,
            "rejected hellos must not advance ts into the edge skew window: {ts} vs {wall}"
        );
    }
    task.abort();
    server.abort();
}

struct TestChild(std::process::Child);
impl Drop for TestChild {
    fn drop(&mut self) {
        let _ = self.0.kill();
        let _ = self.0.wait();
    }
}

async fn next_edge_reply(
    ws: &mut tokio_tungstenite::WebSocketStream<tokio::net::TcpStream>,
) -> Value {
    loop {
        match ws.next().await.expect("edge frame").expect("edge text") {
            Message::Text(text) => {
                return serde_json::from_str::<Value>(&text).expect("reply json");
            }
            Message::Close(_) => panic!("edge closed early"),
            _ => continue,
        }
    }
}

fn temp_path(prefix: &str) -> std::path::PathBuf {
    use std::sync::atomic::{AtomicU64, Ordering};
    use std::time::{SystemTime, UNIX_EPOCH};
    static SEQ: AtomicU64 = AtomicU64::new(1);
    let nanos = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    std::env::temp_dir().join(format!(
        "sevn-{prefix}-{}-{nanos}-{}.tmp",
        std::process::id(),
        SEQ.fetch_add(1, Ordering::Relaxed)
    ))
}

#[tokio::test]
async fn edge_bridge_gates_peer_hello_and_relays_hooks_and_presence() {
    use serde_json::json;
    use sevn_link::bridge::{read_frame, write_frame};
    use sevn_link_proto::{Frame, HELLO_VERSION, validate_hello};
    use tokio::net::UnixListener;

    let seed = [41_u8; 32];
    let key_path = temp_path("edge-key");
    std::fs::write(&key_path, hex::encode(seed)).expect("write seed");
    let sock_path = temp_path("edge-sock");
    let _ = std::fs::remove_file(&sock_path);

    let host_listener = UnixListener::bind(&sock_path).expect("bind unix");
    let edge_listener = TcpListener::bind("127.0.0.1:0").await.expect("bind ws");
    let edge_addr = edge_listener.local_addr().expect("edge addr");

    let host_task = tokio::spawn(async move {
        let (mut stream, _) = host_listener.accept().await.expect("host accept");
        let hello = read_frame(&mut stream)
            .await
            .expect("read hello")
            .expect("hello frame");
        assert_eq!(validate_hello(&hello), Ok(HELLO_VERSION));
        write_frame(
            &mut stream,
            &Frame::Hello {
                version: HELLO_VERSION,
            },
        )
        .await
        .expect("write hello");

        // Unsigned peer hello: the host refuses it.
        let first = read_frame(&mut stream)
            .await
            .expect("read peer hello")
            .expect("peer hello");
        match first {
            Frame::EdgeRequest { id, kind, payload } => {
                assert_eq!(kind, "peer.hello");
                assert_eq!(payload["peer"], "peer_unsigned");
                assert_eq!(payload["hello"]["sig"], "");
                write_frame(
                    &mut stream,
                    &Frame::EdgeResponse {
                        id,
                        kind,
                        payload: json!({"accept": false}),
                    },
                )
                .await
                .expect("reject peer");
            }
            other => panic!("expected peer hello request, got {other:?}"),
        }

        // Host-approved peer hello carries TURN credentials for the host relay.
        let second = read_frame(&mut stream)
            .await
            .expect("read approved hello")
            .expect("approved hello");
        match second {
            Frame::EdgeRequest { id, kind, payload } => {
                assert_eq!(kind, "peer.hello");
                assert_eq!(payload["peer"], "peer_ok");
                write_frame(
                    &mut stream,
                    &Frame::EdgeResponse {
                        id,
                        kind,
                        payload: json!({
                            "accept": true,
                            "turn": {
                                "urls": ["turn:127.0.0.1:1?transport=udp"],
                                "username": "1:host_edge:host",
                                "credential": "cred",
                                "ttl": 3600
                            }
                        }),
                    },
                )
                .await
                .expect("accept peer");
            }
            other => panic!("expected approved peer hello, got {other:?}"),
        }

        // Hook requests are answered with hook.response through the bridge.
        let hook_req = read_frame(&mut stream)
            .await
            .expect("read hook")
            .expect("hook frame");
        match hook_req {
            Frame::EdgeRequest { id, kind, payload } => {
                assert_eq!(kind, "hook");
                assert_eq!(payload["route_id"], "route_1");
                assert_eq!(payload["headers"]["X-Sevn-Delivery"], "delivery-1");
                write_frame(
                    &mut stream,
                    &Frame::EdgeResponse {
                        id,
                        kind,
                        payload: json!({"status": 202, "body": "{\"job_id\":\"job_1\"}"}),
                    },
                )
                .await
                .expect("hook response");
            }
            other => panic!("expected hook request, got {other:?}"),
        }

        // Presence queries are answered with presence.result through the bridge.
        let presence_req = read_frame(&mut stream)
            .await
            .expect("read presence")
            .expect("presence frame");
        match presence_req {
            Frame::EdgeRequest { id, kind, payload } => {
                assert_eq!(kind, "presence.query");
                assert_eq!(payload["device_id"], "dev_x");
                write_frame(
                    &mut stream,
                    &Frame::EdgeResponse {
                        id,
                        kind,
                        payload: json!({"online": true}),
                    },
                )
                .await
                .expect("presence response");
            }
            other => panic!("expected presence request, got {other:?}"),
        }
    });

    let edge_task = tokio::spawn(async move {
        let (stream, _) = edge_listener.accept().await.expect("edge accept");
        let mut ws = accept_async(stream).await.expect("ws accept");
        let hello = ws.next().await.expect("hello").expect("text");
        let Message::Text(hello_text) = hello else {
            panic!("expected host hello text");
        };
        let hello: Value = serde_json::from_str(&hello_text).expect("hello json");
        assert_eq!(hello["t"], "hello");
        assert_eq!(hello["host_id"], "host_edge");
        ws.send(Message::Text(json!({"t": "hello.ok"}).to_string().into()))
            .await
            .expect("hello ok");

        let mut replies = Vec::new();

        ws.send(Message::Text(
            json!({
                "t": "peer.hello",
                "peer": "peer_unsigned",
                "hello": {"device_id": "dev_x", "ts": 123, "sig": ""}
            })
            .to_string()
            .into(),
        ))
        .await
        .expect("send unsigned hello");
        replies.push(next_edge_reply(&mut ws).await);

        ws.send(Message::Text(
            json!({
                "t": "peer.hello",
                "peer": "peer_ok",
                "hello": {"device_id": "dev_x", "ts": 124, "sig": "c2ln"}
            })
            .to_string()
            .into(),
        ))
        .await
        .expect("send approved hello");
        replies.push(next_edge_reply(&mut ws).await);

        ws.send(Message::Text(
            json!({
                "t": "hook",
                "id": "hook_1",
                "route_id": "route_1",
                "headers": {"X-Sevn-Delivery": "delivery-1"},
                "body": "e30="
            })
            .to_string()
            .into(),
        ))
        .await
        .expect("send hook");
        replies.push(next_edge_reply(&mut ws).await);

        ws.send(Message::Text(
            json!({
                "t": "presence.query",
                "id": "pres_1",
                "device_id": "dev_x",
                "ts": 125,
                "sig": "c2ln"
            })
            .to_string()
            .into(),
        ))
        .await
        .expect("send presence");
        replies.push(next_edge_reply(&mut ws).await);
        replies
    });

    let child = std::process::Command::new(env!("CARGO_BIN_EXE_sevn-link"))
        .args([
            "--sock",
            sock_path.to_str().expect("sock path"),
            "--log-json",
            "--edge-url",
            &format!("ws://{edge_addr}"),
            "--host-id",
            "host_edge",
            "--host-key-file",
            key_path.to_str().expect("key path"),
        ])
        .stdout(std::process::Stdio::null())
        .stderr(std::process::Stdio::null())
        .spawn()
        .expect("spawn sevn-link");
    let _child = TestChild(child);

    let replies = tokio::time::timeout(std::time::Duration::from_secs(8), edge_task)
        .await
        .expect("edge timeout")
        .expect("edge task");
    assert_eq!(
        replies[0],
        json!({"t": "peer.reject", "peer": "peer_unsigned"})
    );
    assert_eq!(replies[1], json!({"t": "peer.accept", "peer": "peer_ok"}));
    assert_eq!(
        replies[2],
        json!({
            "t": "hook.response",
            "id": "hook_1",
            "status": 202,
            "body": "{\"job_id\":\"job_1\"}"
        })
    );
    assert_eq!(
        replies[3],
        json!({"t": "presence.result", "id": "pres_1", "online": true})
    );
    tokio::time::timeout(std::time::Duration::from_secs(3), host_task)
        .await
        .expect("host timeout")
        .expect("host task");
    let _ = std::fs::remove_file(&sock_path);
    let _ = std::fs::remove_file(&key_path);
}

fn stun_type(method: u16, class: u16) -> u16 {
    (method & 0x000f)
        | ((method & 0x0070) << 1)
        | ((method & 0x0f80) << 2)
        | ((class & 1) << 4)
        | ((class & 2) << 7)
}

fn decode_stun_type(value: u16) -> (u16, u16) {
    (
        (value & 0x000f) | ((value & 0x00e0) >> 1) | ((value & 0x3e00) >> 2),
        ((value & 0x0010) >> 4) | ((value & 0x0100) >> 7),
    )
}

fn stun_response(request: &[u8], method: u16, class: u16, attrs: &[(u16, Vec<u8>)]) -> Vec<u8> {
    let mut body = Vec::new();
    for (kind, value) in attrs {
        body.extend_from_slice(&kind.to_be_bytes());
        body.extend_from_slice(&(value.len() as u16).to_be_bytes());
        body.extend_from_slice(value);
        while body.len() % 4 != 0 {
            body.push(0);
        }
    }
    let mut out = Vec::with_capacity(20 + body.len());
    out.extend_from_slice(&stun_type(method, class).to_be_bytes());
    out.extend_from_slice(&(body.len() as u16).to_be_bytes());
    out.extend_from_slice(&0x2112_a442_u32.to_be_bytes());
    out.extend_from_slice(&request[8..20]);
    out.extend_from_slice(&body);
    out
}

fn has_stun_attr(request: &[u8], want: u16) -> bool {
    let mut offset = 20;
    while offset + 4 <= request.len() {
        let kind = u16::from_be_bytes([request[offset], request[offset + 1]]);
        let len = u16::from_be_bytes([request[offset + 2], request[offset + 3]]) as usize;
        if kind == want {
            return true;
        }
        offset += 4 + ((len + 3) & !3);
    }
    false
}

fn xor_address(ip: [u8; 4], port: u16) -> Vec<u8> {
    let magic = 0x2112_a442_u32;
    let mut out = Vec::with_capacity(8);
    out.push(0);
    out.push(1);
    out.extend_from_slice(&(port ^ (magic >> 16) as u16).to_be_bytes());
    let ip_u32 = u32::from_be_bytes(ip);
    out.extend_from_slice(&(ip_u32 ^ magic).to_be_bytes());
    out
}

fn fake_turn_reply(
    request: &[u8],
    peer: SocketAddr,
    counter: &std::sync::atomic::AtomicUsize,
) -> Option<Vec<u8>> {
    if request.len() < 20 {
        return None;
    }
    let (method, class) = decode_stun_type(u16::from_be_bytes([request[0], request[1]]));
    if class != 0 {
        return None;
    }
    match method {
        0x003 => {
            if has_stun_attr(request, 0x0006) {
                counter.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
                let lifetime = 600_u32.to_be_bytes().to_vec();
                Some(stun_response(
                    request,
                    method,
                    2,
                    &[
                        (0x0016, xor_address([127, 0, 0, 1], 51000)),
                        (
                            0x0020,
                            match peer.ip() {
                                IpAddr::V4(ip) => xor_address(ip.octets(), peer.port()),
                                IpAddr::V6(_) => {
                                    xor_address(Ipv4Addr::LOCALHOST.octets(), peer.port())
                                }
                            },
                        ),
                        (0x000d, lifetime),
                    ],
                ))
            } else {
                Some(stun_response(
                    request,
                    method,
                    3,
                    &[
                        (0x0009, vec![0, 0, 4, 1]),
                        (0x0014, b"sevn".to_vec()),
                        (0x0015, b"testnonce".to_vec()),
                    ],
                ))
            }
        }
        0x008 | 0x004 => Some(stun_response(request, method, 2, &[])),
        _ => None,
    }
}

async fn spawn_fake_turn_server() -> (SocketAddr, std::sync::Arc<std::sync::atomic::AtomicUsize>) {
    use std::sync::Arc;
    use std::sync::atomic::AtomicUsize;
    let sock = UdpSocket::bind("127.0.0.1:0").await.expect("bind turn");
    let addr = sock.local_addr().expect("turn addr");
    let allocations = Arc::new(AtomicUsize::new(0));
    let counter = Arc::clone(&allocations);
    tokio::spawn(async move {
        let mut buf = vec![0_u8; 2048];
        loop {
            let Ok((size, peer)) = sock.recv_from(&mut buf).await else {
                return;
            };
            if let Some(response) = fake_turn_reply(&buf[..size], peer, &counter) {
                let _ = sock.send_to(&response, peer).await;
            }
        }
    });
    (addr, allocations)
}

async fn spawn_fake_turn_tcp_server(
    bind: &str,
) -> (SocketAddr, std::sync::Arc<std::sync::atomic::AtomicUsize>) {
    use std::sync::Arc;
    use std::sync::atomic::AtomicUsize;
    let listener = TcpListener::bind(bind).await.expect("bind tcp turn");
    let addr = listener.local_addr().expect("tcp turn addr");
    let allocations = Arc::new(AtomicUsize::new(0));
    let counter = Arc::clone(&allocations);
    tokio::spawn(async move {
        let Ok((mut stream, peer)) = listener.accept().await else {
            return;
        };
        loop {
            let mut prefix = [0_u8; 4];
            if stream.read_exact(&mut prefix).await.is_err() {
                return;
            }
            let length = u16::from_be_bytes([prefix[2], prefix[3]]) as usize;
            let total = if prefix[0] >> 6 == 0 {
                20 + length
            } else {
                4 + length.next_multiple_of(4)
            };
            let mut request = vec![0_u8; total];
            request[..4].copy_from_slice(&prefix);
            if stream.read_exact(&mut request[4..]).await.is_err() {
                return;
            }
            if let Some(response) = fake_turn_reply(&request, peer, &counter)
                && stream.write_all(&response).await.is_err()
            {
                return;
            }
        }
    });
    (addr, allocations)
}

#[tokio::test]
async fn turn_tcp_endpoint_allocates_over_tcp() {
    let (addr, allocations) = spawn_fake_turn_tcp_server("127.0.0.1:0").await;
    let credentials = TurnCredentials::from_json(&json!({
        "urls": [format!("turn:127.0.0.1:{}?transport=tcp", addr.port())],
        "username": "1:host_edge:host",
        "credential": "cred",
        "ttl": 3600
    }))
    .expect("credentials");
    let bringup = tokio::time::timeout(
        std::time::Duration::from_secs(8),
        sevn_link::turn::allocate(&credentials, None),
    )
    .await
    .expect("tcp allocation timeout")
    .expect("tcp allocation");
    assert!(bringup.stream);
    assert!(bringup.side.relayed().port() > 0);
    assert!(allocations.load(std::sync::atomic::Ordering::SeqCst) >= 1);
}

#[tokio::test]
async fn turn_ipv6_endpoint_resolves_and_allocates() {
    let (addr, allocations) = spawn_fake_turn_tcp_server("[::1]:0").await;
    assert!(addr.is_ipv6());
    let credentials = TurnCredentials::from_json(&json!({
        "urls": [format!("turn:[::1]:{}?transport=tcp", addr.port())],
        "username": "1:host_edge:host",
        "credential": "cred",
        "ttl": 3600
    }))
    .expect("credentials");
    let bringup = tokio::time::timeout(
        std::time::Duration::from_secs(8),
        sevn_link::turn::allocate(&credentials, None),
    )
    .await
    .expect("ipv6 allocation timeout")
    .expect("ipv6 allocation");
    assert!(bringup.stream);
    assert!(allocations.load(std::sync::atomic::Ordering::SeqCst) >= 1);
}

#[tokio::test]
async fn edge_peer_allocates_turn_and_answers_with_relay_candidate() {
    use sevn_link::peer::{PeerCommand, PeerEvent, spawn};
    use str0m::Rtc;
    use str0m::channel::{ChannelConfig, Reliability};
    use tokio::sync::mpsc;

    let (addr, allocations) = spawn_fake_turn_server().await;
    let credentials = TurnCredentials::from_json(&json!({
        "urls": [format!("turn:{}:{}?transport=udp", addr.ip(), addr.port())],
        "username": "1:host_edge:host",
        "credential": "cred",
        "ttl": 3600
    }))
    .expect("credentials");

    let mut host_rtc = Rtc::builder()
        .clear_codecs()
        .build(std::time::Instant::now());
    let mut change = host_rtc.sdp_api();
    for (id, label) in [(0_u16, "rpc"), (1, "events"), (2, "files")] {
        change.add_channel_with_config(ChannelConfig {
            label: label.to_owned(),
            ordered: true,
            reliability: Reliability::Reliable,
            negotiated: Some(id),
            protocol: String::new(),
        });
    }
    let (host_offer, _pending) = change.apply().expect("host offer");
    let offer_sdp = host_offer.to_sdp_string();

    let (cmd_tx, cmd_rx) = mpsc::channel::<PeerCommand>(8);
    let (event_tx, mut event_rx) = mpsc::channel(16);
    let task = spawn(
        "edge_turn".into(),
        json!({"kind": "offer", "sdp": offer_sdp}),
        cmd_rx,
        event_tx,
        Some(sevn_link::screen::CaptureSource::Disabled),
        Some(credentials),
    );
    let answer = tokio::time::timeout(std::time::Duration::from_secs(8), async {
        loop {
            let envelope = event_rx.recv().await.expect("peer event");
            if let PeerEvent::Signal(value) = envelope.event
                && value["kind"] == "answer"
            {
                break value;
            }
        }
    })
    .await
    .expect("answer timeout");
    let candidates = answer["candidates"].as_array().expect("candidates");
    assert!(
        candidates
            .iter()
            .filter_map(Value::as_str)
            .any(|line| line.contains(" typ relay")),
        "answer did not advertise a relay candidate: {candidates:?}"
    );
    assert!(allocations.load(std::sync::atomic::Ordering::SeqCst) >= 1);
    let _ = cmd_tx
        .send(PeerCommand::Close {
            code: 1000,
            reason: "done".into(),
        })
        .await;
    task.abort();
}

#[tokio::test]
async fn edge_relay_peer_negotiates_video_track_and_attaches_screen() {
    use sevn_link::peer::{PeerCommand, PeerEvent, spawn};
    use sevn_link::screen::{CaptureSource, TestPattern};
    use sevn_link::signal::media;
    use str0m::Rtc;
    use str0m::channel::{ChannelConfig, Reliability};
    use str0m::media::{Direction, MediaKind};
    use tokio::sync::mpsc;

    let (addr, allocations) = spawn_fake_turn_server().await;
    let credentials = TurnCredentials::from_json(&json!({
        "urls": [format!("turn:{}:{}?transport=udp", addr.ip(), addr.port())],
        "username": "1:host_edge:host",
        "credential": "cred",
        "ttl": 3600
    }))
    .expect("credentials");

    let mut host_rtc = media::configure(Rtc::builder()).build(std::time::Instant::now());
    let mut change = host_rtc.sdp_api();
    for (id, label) in [(0_u16, "rpc"), (1, "events"), (2, "files")] {
        change.add_channel_with_config(ChannelConfig {
            label: label.to_owned(),
            ordered: true,
            reliability: Reliability::Reliable,
            negotiated: Some(id),
            protocol: String::new(),
        });
    }
    change.add_media(
        MediaKind::Video,
        Direction::RecvOnly,
        Some("sevn".to_owned()),
        Some("screen".to_owned()),
        None,
    );
    let (host_offer, _pending) = change.apply().expect("host offer with video");
    let offer_sdp = host_offer.to_sdp_string();

    let (cmd_tx, cmd_rx) = mpsc::channel::<PeerCommand>(8);
    let (event_tx, mut event_rx) = mpsc::channel(16);
    let task = spawn(
        "edge_screen".into(),
        json!({"kind": "offer", "sdp": offer_sdp}),
        cmd_rx,
        event_tx,
        Some(CaptureSource::TestPattern(TestPattern::default())),
        Some(credentials),
    );
    let answer = tokio::time::timeout(std::time::Duration::from_secs(8), async {
        loop {
            let envelope = event_rx.recv().await.expect("peer event");
            if let PeerEvent::Signal(value) = envelope.event
                && value["kind"] == "answer"
            {
                break value;
            }
        }
    })
    .await
    .expect("answer timeout");
    let sdp = answer["sdp"].as_str().expect("answer sdp");
    assert!(sdp.contains("m=video"), "answer lacks video m-line: {sdp}");
    assert!(
        sdp.to_ascii_lowercase().contains("h264"),
        "answer lacks H264 codec: {sdp}"
    );
    assert!(allocations.load(std::sync::atomic::Ordering::SeqCst) >= 1);

    cmd_tx
        .send(PeerCommand::Screen {
            attach: true,
            request_id: Some("attach-1".into()),
        })
        .await
        .expect("screen command");
    let attached = tokio::time::timeout(std::time::Duration::from_secs(5), async {
        loop {
            let envelope = event_rx.recv().await.expect("peer event");
            if let PeerEvent::Screen { request_id, error } = envelope.event
                && request_id == "attach-1"
            {
                break error;
            }
        }
    })
    .await
    .expect("attach response timeout");
    assert_eq!(attached, None, "screen attach failed: {attached:?}");

    let _ = cmd_tx
        .send(PeerCommand::Screen {
            attach: false,
            request_id: None,
        })
        .await;
    let _ = cmd_tx
        .send(PeerCommand::Close {
            code: 1000,
            reason: "done".into(),
        })
        .await;
    task.abort();
}

#[tokio::test]
async fn edge_relay_peer_reports_screen_capture_failure_reason() {
    use sevn_link::peer::{PeerCommand, PeerEvent, spawn};
    use sevn_link::screen::CaptureSource;
    use str0m::Rtc;
    use str0m::channel::{ChannelConfig, Reliability};
    use tokio::sync::mpsc;

    let (addr, _allocations) = spawn_fake_turn_server().await;
    let credentials = TurnCredentials::from_json(&json!({
        "urls": [format!("turn:{}:{}?transport=udp", addr.ip(), addr.port())],
        "username": "1:host_edge:host",
        "credential": "cred",
        "ttl": 3600
    }))
    .expect("credentials");
    let mut host_rtc = Rtc::builder()
        .clear_codecs()
        .build(std::time::Instant::now());
    let mut change = host_rtc.sdp_api();
    for (id, label) in [(0_u16, "rpc"), (1, "events"), (2, "files")] {
        change.add_channel_with_config(ChannelConfig {
            label: label.to_owned(),
            ordered: true,
            reliability: Reliability::Reliable,
            negotiated: Some(id),
            protocol: String::new(),
        });
    }
    let (host_offer, _pending) = change.apply().expect("host offer");
    let offer_sdp = host_offer.to_sdp_string();

    let (cmd_tx, cmd_rx) = mpsc::channel::<PeerCommand>(8);
    let (event_tx, mut event_rx) = mpsc::channel(16);
    let task = spawn(
        "edge_screen_fail".into(),
        json!({"kind": "offer", "sdp": offer_sdp}),
        cmd_rx,
        event_tx,
        Some(CaptureSource::Disabled),
        Some(credentials),
    );
    tokio::time::timeout(std::time::Duration::from_secs(8), async {
        loop {
            let envelope = event_rx.recv().await.expect("peer event");
            if let PeerEvent::Signal(value) = envelope.event
                && value["kind"] == "answer"
            {
                break;
            }
        }
    })
    .await
    .expect("answer timeout");

    cmd_tx
        .send(PeerCommand::Screen {
            attach: true,
            request_id: Some("attach-fail".into()),
        })
        .await
        .expect("screen command");
    let error = tokio::time::timeout(std::time::Duration::from_secs(5), async {
        loop {
            let envelope = event_rx.recv().await.expect("peer event");
            if let PeerEvent::Screen { request_id, error } = envelope.event
                && request_id == "attach-fail"
            {
                break error;
            }
        }
    })
    .await
    .expect("attach response timeout")
    .expect("capture failure reason");
    assert_eq!(error.0, "not_available");
    assert!(error.1.contains("unavailable"), "{}", error.1);
    task.abort();
}
