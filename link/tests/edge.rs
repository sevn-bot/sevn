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

#[test]
fn turn_credentials_accept_cloudflare_realtime_urls_and_opaque_username() {
    let username =
        "g26b1074e1.ASucXudeOkXwNPKp1ohmEDV8jAieB4b3c6m3t9dVTP8OUepixHMob9HYdQfAFRCKi9CClG4";
    assert!(username.len() <= 126);
    let urls = [
        "turn:turn.cloudflare.com:3478?transport=udp",
        "turn:turn.cloudflare.com:3478?transport=tcp",
        "turns:turn.cloudflare.com:5349?transport=tcp",
        "turn:turn.cloudflare.com:443?transport=udp",
        "turn:turn.cloudflare.com:80?transport=tcp",
        "turns:turn.cloudflare.com:443?transport=tcp",
    ];
    let response = json!({
        "urls": urls,
        "username": username,
        "credential": "credential",
        "ttl": 3600
    });
    let creds = TurnCredentials::from_json(&response).expect("credentials");
    assert_eq!(creds.username, username);
    let endpoints = creds.endpoints();
    assert_eq!(endpoints.len(), urls.len());
    assert!(endpoints.iter().any(|e| e.udp() && e.port == 443));
    assert!(endpoints.iter().any(|e| e.tcp() && e.port == 80));
    assert!(endpoints.iter().any(|e| e.tls() && e.port == 5349));
    assert!(endpoints.iter().any(|e| e.tls() && e.port == 443));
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
                assert_eq!(payload["nonce"], "AAAAAAAAAAAAAAAAAAAAAA");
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
        // Hand the socket back open: sevn-link exits when the host hangs up, and could do so
        // before it has passed the last frame on to the edge.
        stream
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
                "nonce": "AAAAAAAAAAAAAAAAAAAAAA",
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

async fn spawn_fake_turn_tcp_server_tracked(
    bind: &str,
) -> (
    SocketAddr,
    std::sync::Arc<std::sync::atomic::AtomicUsize>,
    tokio::sync::oneshot::Receiver<()>,
) {
    use std::sync::Arc;
    use std::sync::atomic::AtomicUsize;
    let listener = TcpListener::bind(bind).await.expect("bind tcp turn");
    let addr = listener.local_addr().expect("tcp turn addr");
    let allocations = Arc::new(AtomicUsize::new(0));
    let counter = Arc::clone(&allocations);
    let (closed_tx, closed_rx) = tokio::sync::oneshot::channel();
    tokio::spawn(async move {
        let mut closed = Some(closed_tx);
        let Ok((mut stream, peer)) = listener.accept().await else {
            return;
        };
        loop {
            let mut prefix = [0_u8; 4];
            if stream.read_exact(&mut prefix).await.is_err() {
                if let Some(tx) = closed.take() {
                    let _ = tx.send(());
                }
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
                if let Some(tx) = closed.take() {
                    let _ = tx.send(());
                }
                return;
            }
            if let Some(response) = fake_turn_reply(&request, peer, &counter)
                && stream.write_all(&response).await.is_err()
            {
                if let Some(tx) = closed.take() {
                    let _ = tx.send(());
                }
                return;
            }
        }
    });
    (addr, allocations, closed_rx)
}

async fn spawn_fake_turn_tcp_server(
    bind: &str,
) -> (SocketAddr, std::sync::Arc<std::sync::atomic::AtomicUsize>) {
    let (addr, allocations, _closed) = spawn_fake_turn_tcp_server_tracked(bind).await;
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

fn edge_offer_sdp() -> String {
    use str0m::Rtc;
    use str0m::channel::{ChannelConfig, Reliability};

    let mut rtc = Rtc::builder()
        .clear_codecs()
        .build(std::time::Instant::now());
    let mut change = rtc.sdp_api();
    for (id, label) in [(0_u16, "rpc"), (1, "events"), (2, "files")] {
        change.add_channel_with_config(ChannelConfig {
            label: label.to_owned(),
            ordered: true,
            reliability: Reliability::Reliable,
            negotiated: Some(id),
            protocol: String::new(),
        });
    }
    let (offer, _pending) = change.apply().expect("host offer");
    offer.to_sdp_string()
}

fn spawn_fake_bridge_host<F>(
    listener: tokio::net::UnixListener,
    turn_urls: F,
    retry_peer_hello: bool,
) -> (
    mpsc::UnboundedReceiver<sevn_link_proto::Frame>,
    tokio::task::JoinHandle<()>,
)
where
    F: Fn(&str) -> Vec<String> + Send + Sync + 'static,
{
    use sevn_link::bridge::{read_frame, write_frame};
    use sevn_link_proto::{Frame, HELLO_VERSION, validate_hello};

    let (tx, rx) = mpsc::unbounded_channel();
    let task = tokio::spawn(async move {
        let (mut stream, _) = listener.accept().await.expect("host accept");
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
        loop {
            match read_frame(&mut stream).await {
                Ok(Some(Frame::EdgeRequest { id, kind, payload })) if kind == "peer.hello" => {
                    let peer = payload
                        .get("peer")
                        .and_then(Value::as_str)
                        .unwrap_or_default();
                    let urls = turn_urls(peer);
                    let response = if retry_peer_hello {
                        json!({"accept": false, "retry": true})
                    } else {
                        json!({
                            "accept": true,
                            "turn": {
                                "urls": urls,
                                "username": "1:host_edge:host",
                                "credential": "cred",
                                "ttl": 3600
                            }
                        })
                    };
                    let frame = Frame::EdgeResponse {
                        id,
                        kind,
                        payload: response,
                    };
                    if write_frame(&mut stream, &frame).await.is_err() {
                        break;
                    }
                }
                Ok(Some(frame)) => {
                    if tx.send(frame).is_err() {
                        break;
                    }
                }
                Ok(None) | Err(_) => break,
            }
        }
    });
    (rx, task)
}

fn spawn_bridge_process(
    sock_path: &std::path::Path,
    key_path: &std::path::Path,
    edge_addr: SocketAddr,
) -> TestChild {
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
    TestChild(child)
}

async fn bridge_fixture(
    prefix: &str,
) -> (
    std::path::PathBuf,
    std::path::PathBuf,
    tokio::net::UnixListener,
    TcpListener,
    SocketAddr,
) {
    let key_path = temp_path(&format!("{prefix}-key"));
    let sock_path = temp_path(&format!("{prefix}-sock"));
    let _ = std::fs::remove_file(&sock_path);
    std::fs::write(&key_path, hex::encode([43_u8; 32])).expect("write seed");
    let host_listener = tokio::net::UnixListener::bind(&sock_path).expect("bind unix");
    let edge_listener = TcpListener::bind("127.0.0.1:0").await.expect("bind ws");
    let edge_addr = edge_listener.local_addr().expect("edge addr");
    (key_path, sock_path, host_listener, edge_listener, edge_addr)
}

async fn next_host_conn_close(
    frames: &mut mpsc::UnboundedReceiver<sevn_link_proto::Frame>,
) -> (String, u16, String) {
    tokio::time::timeout(std::time::Duration::from_secs(5), async {
        loop {
            match frames.recv().await {
                Some(sevn_link_proto::Frame::ConnClose {
                    conn_id,
                    code,
                    reason,
                }) => return (conn_id, code, reason),
                Some(_) => continue,
                None => panic!("host bridge closed before ConnClose"),
            }
        }
    })
    .await
    .expect("ConnClose timeout")
}

async fn assert_no_extra_host_close(frames: &mut mpsc::UnboundedReceiver<sevn_link_proto::Frame>) {
    let deadline = tokio::time::Instant::now() + tokio::time::Duration::from_millis(400);
    loop {
        let left = deadline.saturating_duration_since(tokio::time::Instant::now());
        if left.is_zero() {
            return;
        }
        match tokio::time::timeout(left, frames.recv()).await {
            Ok(Some(sevn_link_proto::Frame::ConnClose { conn_id, .. })) => {
                panic!("duplicate ConnClose for {conn_id}");
            }
            Ok(Some(_)) => continue,
            Ok(None) | Err(_) => return,
        }
    }
}

async fn edge_hello(ws: &mut tokio_tungstenite::WebSocketStream<tokio::net::TcpStream>) {
    let hello = ws.next().await.expect("hello").expect("text");
    let Message::Text(text) = hello else {
        panic!("expected text hello");
    };
    let hello: Value = serde_json::from_str(&text).expect("hello json");
    assert_eq!(hello["t"], "hello");
    ws.send(Message::Text(json!({"t": "hello.ok"}).to_string().into()))
        .await
        .expect("hello ok");
}

async fn edge_accept_peer(
    ws: &mut tokio_tungstenite::WebSocketStream<tokio::net::TcpStream>,
    peer: &str,
) {
    ws.send(Message::Text(
        json!({
            "t": "peer.hello",
            "peer": peer,
            "hello": {"device_id": "dev_1", "ts": 123, "sig": "c2ln"}
        })
        .to_string()
        .into(),
    ))
    .await
    .expect("peer hello");
    loop {
        let reply = next_edge_reply(ws).await;
        if reply.get("t").and_then(Value::as_str) == Some("peer.accept") {
            assert_eq!(reply, json!({"t": "peer.accept", "peer": peer}));
            return;
        }
        assert_ne!(reply.get("t").and_then(Value::as_str), Some("peer.reject"));
    }
}

async fn edge_offer(
    ws: &mut tokio_tungstenite::WebSocketStream<tokio::net::TcpStream>,
    peer: &str,
    sdp: &str,
    wait_answer: bool,
) {
    ws.send(Message::Text(
        json!({
            "t": "signal",
            "peer": peer,
            "signal": {"type": "offer", "sdp": sdp}
        })
        .to_string()
        .into(),
    ))
    .await
    .expect("offer");
    if wait_answer {
        loop {
            let answer = next_edge_reply(ws).await;
            if answer.get("t").and_then(Value::as_str) == Some("signal")
                && answer["signal"]["type"] == "answer"
            {
                return;
            }
        }
    }
}

#[tokio::test]
async fn edge_bridge_notifies_host_once_on_peer_gone() {
    let (key_path, sock_path, host_listener, edge_listener, edge_addr) =
        bridge_fixture("bgone").await;
    let (turn_addr, _allocations) = spawn_fake_turn_server().await;
    let turn_ip = turn_addr.ip();
    let turn_port = turn_addr.port();
    let (mut frames, host_task) = spawn_fake_bridge_host(
        host_listener,
        move |_| vec![format!("turn:{turn_ip}:{turn_port}?transport=udp")],
        false,
    );
    let offer = edge_offer_sdp();
    let edge_task = tokio::spawn(async move {
        let (stream, _) = edge_listener.accept().await.expect("edge accept");
        let mut ws = accept_async(stream).await.expect("ws accept");
        edge_hello(&mut ws).await;
        edge_accept_peer(&mut ws, "peer_1").await;
        edge_offer(&mut ws, "peer_1", &offer, true).await;
        ws.send(Message::Text(
            json!({"t": "peer.gone", "peer": "peer_1"})
                .to_string()
                .into(),
        ))
        .await
        .expect("peer gone");
        tokio::time::sleep(tokio::time::Duration::from_millis(200)).await;
    });
    let _child = spawn_bridge_process(&sock_path, &key_path, edge_addr);
    let (conn_id, code, reason) = next_host_conn_close(&mut frames).await;
    assert!(!conn_id.is_empty());
    assert_eq!((code, reason.as_str()), (1000, "peer gone"));
    assert_no_extra_host_close(&mut frames).await;
    tokio::time::timeout(tokio::time::Duration::from_secs(3), edge_task)
        .await
        .expect("edge task timeout")
        .expect("edge task");
    host_task.abort();
    let _ = std::fs::remove_file(&sock_path);
    let _ = std::fs::remove_file(&key_path);
}

#[tokio::test]
async fn edge_bridge_notifies_host_once_per_peer_on_edge_disconnect() {
    let (key_path, sock_path, host_listener, edge_listener, edge_addr) =
        bridge_fixture("bdisc").await;
    let (turn_addr, _allocations) = spawn_fake_turn_server().await;
    let turn_ip = turn_addr.ip();
    let turn_port = turn_addr.port();
    let (mut frames, host_task) = spawn_fake_bridge_host(
        host_listener,
        move |_| vec![format!("turn:{turn_ip}:{turn_port}?transport=udp")],
        false,
    );
    let offer = edge_offer_sdp();
    let edge_task = tokio::spawn(async move {
        let (stream, _) = edge_listener.accept().await.expect("edge accept");
        let mut ws = accept_async(stream).await.expect("ws accept");
        edge_hello(&mut ws).await;
        for peer in ["peer_1", "peer_2"] {
            edge_accept_peer(&mut ws, peer).await;
            edge_offer(&mut ws, peer, &offer, true).await;
        }
        ws.close(None).await.expect("close edge");
        tokio::time::sleep(tokio::time::Duration::from_millis(200)).await;
    });
    let _child = spawn_bridge_process(&sock_path, &key_path, edge_addr);
    let (first_id, first_code, first_reason) = next_host_conn_close(&mut frames).await;
    let (second_id, second_code, second_reason) = next_host_conn_close(&mut frames).await;
    assert_ne!(first_id, second_id);
    assert_eq!(
        (first_code, first_reason.as_str()),
        (1011, "edge disconnected")
    );
    assert_eq!(
        (second_code, second_reason.as_str()),
        (1011, "edge disconnected")
    );
    assert_no_extra_host_close(&mut frames).await;
    tokio::time::timeout(tokio::time::Duration::from_secs(3), edge_task)
        .await
        .expect("edge task timeout")
        .expect("edge task");
    host_task.abort();
    let _ = std::fs::remove_file(&sock_path);
    let _ = std::fs::remove_file(&key_path);
}

#[tokio::test]
async fn edge_bridge_notifies_host_once_on_replaced_and_peer_gone() {
    let (key_path, sock_path, host_listener, edge_listener, edge_addr) =
        bridge_fixture("brepl").await;
    let (turn_addr, _allocations) = spawn_fake_turn_server().await;
    let turn_ip = turn_addr.ip();
    let turn_port = turn_addr.port();
    let (mut frames, host_task) = spawn_fake_bridge_host(
        host_listener,
        move |_| vec![format!("turn:{turn_ip}:{turn_port}?transport=udp")],
        false,
    );
    let offer = edge_offer_sdp();
    let edge_task = tokio::spawn(async move {
        let (stream, _) = edge_listener.accept().await.expect("edge accept");
        let mut ws = accept_async(stream).await.expect("ws accept");
        edge_hello(&mut ws).await;
        edge_accept_peer(&mut ws, "peer_1").await;
        edge_offer(&mut ws, "peer_1", &offer, true).await;
        edge_offer(&mut ws, "peer_1", &offer, true).await;
        ws.send(Message::Text(
            json!({"t": "peer.gone", "peer": "peer_1"})
                .to_string()
                .into(),
        ))
        .await
        .expect("peer gone");
        tokio::time::sleep(tokio::time::Duration::from_millis(200)).await;
    });
    let _child = spawn_bridge_process(&sock_path, &key_path, edge_addr);
    let (old_id, old_code, old_reason) = next_host_conn_close(&mut frames).await;
    assert_eq!((old_code, old_reason.as_str()), (1000, "replaced"));
    let (new_id, new_code, new_reason) = next_host_conn_close(&mut frames).await;
    assert_eq!((new_code, new_reason.as_str()), (1000, "peer gone"));
    assert_ne!(old_id, new_id, "replacement must use a fresh conn_id");
    assert_no_extra_host_close(&mut frames).await;
    tokio::time::timeout(tokio::time::Duration::from_secs(3), edge_task)
        .await
        .expect("edge task timeout")
        .expect("edge task");
    host_task.abort();
    let _ = std::fs::remove_file(&sock_path);
    let _ = std::fs::remove_file(&key_path);
}

#[tokio::test]
async fn edge_bridge_notifies_host_once_on_turn_failure_and_peer_error() {
    let (key_path, sock_path, host_listener, edge_listener, edge_addr) =
        bridge_fixture("berr").await;
    let (turn_addr, _allocations) = spawn_fake_turn_server().await;
    let turn_ip = turn_addr.ip();
    let turn_port = turn_addr.port();
    let (mut frames, host_task) = spawn_fake_bridge_host(
        host_listener,
        move |peer| {
            if peer == "peer_turn" {
                vec!["turn:127.0.0.1:1?transport=tcp".to_owned()]
            } else {
                vec![format!("turn:{turn_ip}:{turn_port}?transport=udp")]
            }
        },
        false,
    );
    let offer = edge_offer_sdp();
    let edge_task = tokio::spawn(async move {
        let (stream, _) = edge_listener.accept().await.expect("edge accept");
        let mut ws = accept_async(stream).await.expect("ws accept");
        edge_hello(&mut ws).await;
        // Accept both first: edge_accept_peer drops other replies, such as an early peer.close.
        edge_accept_peer(&mut ws, "peer_turn").await;
        edge_accept_peer(&mut ws, "peer_error").await;
        edge_offer(&mut ws, "peer_turn", &offer, false).await;
        edge_offer(&mut ws, "peer_error", "not-a-valid-sdp", false).await;
        let mut closes = Vec::new();
        while closes.len() < 2 {
            let reply = next_edge_reply(&mut ws).await;
            if reply.get("t").and_then(Value::as_str) == Some("peer.close") {
                closes.push((
                    reply["peer"].as_str().unwrap_or_default().to_owned(),
                    reply["code"].as_u64(),
                    reply["reason"].as_str().unwrap_or_default().to_owned(),
                ));
            }
        }
        closes.sort();
        assert_eq!(
            closes,
            vec![
                ("peer_error".to_owned(), Some(1011), "peer error".to_owned()),
                ("peer_turn".to_owned(), Some(1011), "peer error".to_owned()),
            ]
        );
    });
    let _child = spawn_bridge_process(&sock_path, &key_path, edge_addr);
    let (first_id, first_code, first_reason) = next_host_conn_close(&mut frames).await;
    let (second_id, second_code, second_reason) = next_host_conn_close(&mut frames).await;
    assert_ne!(first_id, second_id);
    assert_eq!((first_code, first_reason.as_str()), (1011, "peer error"));
    assert_eq!((second_code, second_reason.as_str()), (1011, "peer error"));
    assert_no_extra_host_close(&mut frames).await;
    tokio::time::timeout(tokio::time::Duration::from_secs(3), edge_task)
        .await
        .expect("edge task timeout")
        .expect("edge task");
    host_task.abort();
    let _ = std::fs::remove_file(&sock_path);
    let _ = std::fs::remove_file(&key_path);
}

#[tokio::test]
async fn turn_uses_every_resolved_address_including_ipv6() {
    let (addr, allocations) = spawn_fake_turn_tcp_server("[::1]:0").await;
    assert!(addr.is_ipv6());
    let resolved: Vec<SocketAddr> = tokio::net::lookup_host(("localhost", addr.port()))
        .await
        .expect("resolve localhost")
        .collect();
    assert!(resolved.iter().any(|item| item.is_ipv4()), "{resolved:?}");
    assert!(resolved.iter().any(|item| item.is_ipv6()), "{resolved:?}");
    let credentials = TurnCredentials::from_json(&json!({
        "urls": [format!("turn:localhost:{}?transport=tcp", addr.port())],
        "username": "1:host_edge:host",
        "credential": "cred",
        "ttl": 3600
    }))
    .expect("credentials");
    let started = std::time::Instant::now();
    let bringup = tokio::time::timeout(
        std::time::Duration::from_secs(4),
        sevn_link::turn::allocate(&credentials, None),
    )
    .await
    .expect("all resolved addresses must be tried")
    .expect("ipv6 fallback allocation");
    assert!(bringup.stream);
    assert!(started.elapsed() < std::time::Duration::from_secs(4));
    assert!(allocations.load(std::sync::atomic::Ordering::SeqCst) >= 1);
}

#[tokio::test]
async fn turn_blackholed_udp_does_not_delay_tcp_fallback() {
    let blackhole = UdpSocket::bind("127.0.0.1:0")
        .await
        .expect("bind blackhole");
    let blackhole_port = blackhole.local_addr().expect("blackhole addr").port();
    let (tcp_addr, allocations) = spawn_fake_turn_tcp_server("127.0.0.1:0").await;
    let credentials = TurnCredentials::from_json(&json!({
        "urls": [
            format!("turn:127.0.0.1:{blackhole_port}?transport=udp"),
            format!("turn:127.0.0.1:{}?transport=tcp", tcp_addr.port())
        ],
        "username": "1:host_edge:host",
        "credential": "cred",
        "ttl": 3600
    }))
    .expect("credentials");
    let started = std::time::Instant::now();
    let bringup = tokio::time::timeout(
        std::time::Duration::from_secs(4),
        sevn_link::turn::allocate(&credentials, None),
    )
    .await
    .expect("tcp endpoint must race the blackholed udp endpoint")
    .expect("tcp fallback allocation");
    assert!(bringup.stream);
    assert!(started.elapsed() < std::time::Duration::from_secs(4));
    assert!(allocations.load(std::sync::atomic::Ordering::SeqCst) >= 1);
    drop(blackhole);
}

#[tokio::test]
async fn turn_urls_share_one_deadline_below_peer_timeout() {
    let first = UdpSocket::bind("127.0.0.1:0").await.expect("bind first");
    let second = UdpSocket::bind("127.0.0.1:0").await.expect("bind second");
    let first_port = first.local_addr().expect("first addr").port();
    let second_port = second.local_addr().expect("second addr").port();
    let credentials = TurnCredentials::from_json(&json!({
        "urls": [
            format!("turn:127.0.0.1:{first_port}?transport=udp"),
            format!("turn:127.0.0.1:{second_port}?transport=udp")
        ],
        "username": "1:host_edge:host",
        "credential": "cred",
        "ttl": 3600
    }))
    .expect("credentials");
    let started = std::time::Instant::now();
    let failed = tokio::time::timeout(
        std::time::Duration::from_secs(12),
        sevn_link::turn::allocate(&credentials, None),
    )
    .await
    .expect("all endpoints must share one deadline well below the 15 s browser timer");
    assert!(failed.is_err());
    assert!(started.elapsed() < std::time::Duration::from_secs(12));
    drop(first);
    drop(second);
}

#[tokio::test]
async fn edge_bridge_relays_turn_fetch_failure_as_retryable() {
    let (key_path, sock_path, host_listener, edge_listener, edge_addr) =
        bridge_fixture("bretry").await;
    let (_frames, host_task) = spawn_fake_bridge_host(host_listener, |_| Vec::new(), true);
    let edge_task = tokio::spawn(async move {
        let (stream, _) = edge_listener.accept().await.expect("edge accept");
        let mut ws = accept_async(stream).await.expect("ws accept");
        edge_hello(&mut ws).await;
        ws.send(Message::Text(
            json!({
                "t": "peer.hello",
                "peer": "peer_retry",
                "hello": {"device_id": "dev_1", "ts": 123, "sig": "c2ln"}
            })
            .to_string()
            .into(),
        ))
        .await
        .expect("peer hello");
        let reply = next_edge_reply(&mut ws).await;
        assert_eq!(reply, json!({"t": "peer.retry", "peer": "peer_retry"}));
        tokio::time::sleep(tokio::time::Duration::from_millis(100)).await;
    });
    let _child = spawn_bridge_process(&sock_path, &key_path, edge_addr);
    tokio::time::timeout(tokio::time::Duration::from_secs(3), edge_task)
        .await
        .expect("edge task timeout")
        .expect("edge task");
    host_task.abort();
    let _ = std::fs::remove_file(&sock_path);
    let _ = std::fs::remove_file(&key_path);
}

#[tokio::test]
async fn dropping_turn_stream_relay_closes_its_read_task() {
    let (addr, _allocations, closed) = spawn_fake_turn_tcp_server_tracked("127.0.0.1:0").await;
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
    drop(bringup);
    tokio::time::timeout(std::time::Duration::from_secs(2), closed)
        .await
        .expect("dropping the relay must close the TURN stream")
        .expect("tracked server channel");
}

#[tokio::test]
async fn edge_bridge_forwards_host_conn_close_to_the_edge_peer() {
    use sevn_link::bridge::{read_frame, write_frame};
    use sevn_link_proto::{Frame, HELLO_VERSION, validate_hello};

    let (key_path, sock_path, host_listener, edge_listener, edge_addr) =
        bridge_fixture("bclose").await;
    let (turn_addr, _allocations) = spawn_fake_turn_server().await;
    let turn_url = format!("turn:{}:{}?transport=udp", turn_addr.ip(), turn_addr.port());
    let (spawned_tx, spawned_rx) = tokio::sync::oneshot::channel::<()>();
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
        loop {
            match read_frame(&mut stream).await {
                Ok(Some(Frame::EdgeRequest { id, kind, .. })) if kind == "peer.hello" => {
                    let payload = json!({
                        "accept": true,
                        "turn": {
                            "urls": [turn_url],
                            "username": "1:host_edge:host",
                            "credential": "cred",
                            "ttl": 3600
                        }
                    });
                    write_frame(&mut stream, &Frame::EdgeResponse { id, kind, payload })
                        .await
                        .expect("peer hello response");
                    tokio::time::timeout(tokio::time::Duration::from_secs(5), spawned_rx)
                        .await
                        .expect("spawn signal timeout")
                        .expect("spawn signal");
                    write_frame(
                        &mut stream,
                        &Frame::ConnClose {
                            conn_id: "edge_peer_1_ctl_2".into(),
                            code: 4003,
                            reason: "revoked".into(),
                        },
                    )
                    .await
                    .expect("conn close");
                    break;
                }
                Ok(Some(_)) => continue,
                Ok(None) | Err(_) => break,
            }
        }
        // Hand the socket back open: sevn-link exits when the host hangs up, and could do so
        // before it has passed the last frame on to the edge.
        stream
    });
    let offer = edge_offer_sdp();
    let edge_task = tokio::spawn(async move {
        let (stream, _) = edge_listener.accept().await.expect("edge accept");
        let mut ws = accept_async(stream).await.expect("ws accept");
        edge_hello(&mut ws).await;
        edge_accept_peer(&mut ws, "peer_1").await;
        edge_offer(&mut ws, "peer_1", &offer, true).await;
        let _ = spawned_tx.send(());
        loop {
            let reply = next_edge_reply(&mut ws).await;
            if reply.get("t").and_then(Value::as_str) == Some("peer.close") {
                assert_eq!(
                    reply,
                    json!({
                        "t": "peer.close",
                        "peer": "peer_1",
                        "code": 4003,
                        "reason": "revoked"
                    })
                );
                return;
            }
        }
    });
    let _child = spawn_bridge_process(&sock_path, &key_path, edge_addr);
    tokio::time::timeout(tokio::time::Duration::from_secs(5), edge_task)
        .await
        .expect("edge task timeout")
        .expect("edge task");
    tokio::time::timeout(tokio::time::Duration::from_secs(5), host_task)
        .await
        .expect("host task timeout")
        .expect("host task");
    let _ = std::fs::remove_file(&sock_path);
    let _ = std::fs::remove_file(&key_path);
}

#[tokio::test]
async fn turn_permission_timeout_clears_pending_and_queues_until_granted() {
    use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
    use std::sync::{Arc, Mutex};

    let turn_sock = UdpSocket::bind("127.0.0.1:0").await.expect("bind turn");
    let turn_addr = turn_sock.local_addr().expect("turn addr");
    let allocations = Arc::new(AtomicUsize::new(0));
    let counter = Arc::clone(&allocations);
    let first_permission = Arc::new(Mutex::new(None::<[u8; 12]>));
    let permission_tids = Arc::new(Mutex::new(Vec::<[u8; 12]>::new()));
    let saw_after_timeout = Arc::new(AtomicBool::new(false));
    let saw_before_timeout = Arc::new(AtomicBool::new(false));
    let server = {
        let first_permission = Arc::clone(&first_permission);
        let permission_tids = Arc::clone(&permission_tids);
        let saw_after_timeout = Arc::clone(&saw_after_timeout);
        let saw_before_timeout = Arc::clone(&saw_before_timeout);
        tokio::spawn(async move {
            let mut buf = vec![0_u8; 2048];
            loop {
                let Ok((size, peer)) = turn_sock.recv_from(&mut buf).await else {
                    return;
                };
                let data = &buf[..size];
                if data
                    .windows(b"after-timeout".len())
                    .any(|window| window == b"after-timeout")
                {
                    saw_after_timeout.store(true, Ordering::SeqCst);
                }
                if data
                    .windows(b"before-timeout".len())
                    .any(|window| window == b"before-timeout")
                {
                    saw_before_timeout.store(true, Ordering::SeqCst);
                }
                if data.len() < 20 {
                    continue;
                }
                let (method, class) = decode_stun_type(u16::from_be_bytes([data[0], data[1]]));
                if class == 0 && method == 0x008 {
                    let tid: [u8; 12] = data[8..20].try_into().expect("transaction id");
                    let mut first = first_permission.lock().expect("first tid lock");
                    if first.is_none() {
                        *first = Some(tid);
                        permission_tids.lock().expect("tids lock").push(tid);
                    }
                    if *first == Some(tid) {
                        // Drop every retransmission of the first transaction so it times out.
                        continue;
                    }
                    let mut tids = permission_tids.lock().expect("tids lock");
                    if !tids.contains(&tid) {
                        tids.push(tid);
                    }
                    drop(tids);
                    drop(first);
                }
                if let Some(response) = fake_turn_reply(data, peer, &counter)
                    && turn_sock.send_to(&response, peer).await.is_err()
                {
                    return;
                }
            }
        })
    };
    let credentials = TurnCredentials::from_json(&json!({
        "urls": [format!("turn:127.0.0.1:{}?transport=udp", turn_addr.port())],
        "username": "1:host_edge:host",
        "credential": "cred",
        "ttl": 3600
    }))
    .expect("credentials");
    let bringup = tokio::time::timeout(
        std::time::Duration::from_secs(4),
        sevn_link::turn::allocate(&credentials, None),
    )
    .await
    .expect("allocation timeout")
    .expect("allocation");
    let sevn_link::turn::RelayBringup {
        mut side,
        sock,
        net_rx: _net_rx,
        stream,
    } = bringup;
    assert!(!stream);
    let peer = SocketAddr::new(IpAddr::V4(Ipv4Addr::new(198, 51, 100, 10)), 40000);
    side.send_payload(peer, b"before-timeout")
        .expect("first payload queues permission");
    side.flush().await.expect("flush permission request");

    // A UDP CreatePermission transaction exhausts its retransmissions in ~7.8 s.
    let started = std::time::Instant::now();
    while started.elapsed() < std::time::Duration::from_millis(8600) {
        tokio::time::sleep(std::time::Duration::from_millis(50)).await;
        side.flush().await.expect("flush during permission timeout");
    }
    assert_eq!(
        permission_tids.lock().expect("tids lock").len(),
        1,
        "the first permission transaction must still be the only request before retry"
    );

    side.send_payload(peer, b"after-timeout")
        .expect("retry payload requests a fresh permission");
    side.flush()
        .await
        .expect("flush retried permission request");
    let mut response_buf = vec![0_u8; 2048];
    let size = tokio::time::timeout(
        std::time::Duration::from_secs(3),
        sock.recv(&mut response_buf),
    )
    .await
    .expect("permission response timeout")
    .expect("permission response");
    let _inbound = side
        .ingest(&response_buf[..size])
        .expect("ingest permission response");
    side.flush().await.expect("flush queued payload");
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(2);
    while !saw_after_timeout.load(Ordering::SeqCst) && std::time::Instant::now() < deadline {
        tokio::time::sleep(std::time::Duration::from_millis(20)).await;
    }
    assert!(
        saw_after_timeout.load(Ordering::SeqCst),
        "payload queued while permission was granted must be sent"
    );
    assert!(
        !saw_before_timeout.load(Ordering::SeqCst),
        "payload queued on the timed-out permission must not be delivered later"
    );
    let tids = permission_tids.lock().expect("tids lock");
    assert_eq!(
        tids.len(),
        2,
        "timeout must clear pending and allow a fresh request"
    );
    server.abort();
}

#[tokio::test]
async fn edge_host_waits_for_hello_ok_before_sending_queued_frames() {
    use sevn_link::config::EdgeConfig;
    use sevn_link::edge_host::{EdgeEvent, run_edge_socket};

    let seed = [53_u8; 32];
    let listener = TcpListener::bind("127.0.0.1:0").await.expect("bind");
    let addr = listener.local_addr().expect("addr");
    let server = tokio::spawn(async move {
        let (stream, _) = listener.accept().await.expect("accept");
        let mut ws = accept_async(stream).await.expect("ws accept");
        let first = ws.next().await.expect("hello").expect("hello frame");
        let Message::Text(text) = first else {
            panic!("expected text hello");
        };
        let hello: Value = serde_json::from_str(&text).expect("hello json");
        assert_eq!(hello["t"], "hello");
        let early = tokio::time::timeout(tokio::time::Duration::from_millis(150), ws.next()).await;
        assert!(
            early.is_err(),
            "bridge sent a frame before hello.ok: {early:?}"
        );
        ws.send(Message::Text(json!({"t": "hello.ok"}).to_string().into()))
            .await
            .expect("hello ok");
        let queued = tokio::time::timeout(tokio::time::Duration::from_secs(2), ws.next())
            .await
            .expect("queued frame timeout")
            .expect("queued frame")
            .expect("queued frame ok");
        let Message::Text(text) = queued else {
            panic!("expected queued text frame");
        };
        assert_eq!(
            serde_json::from_str::<Value>(&text).expect("queued json"),
            json!({"t": "peer.close", "peer": "peer_old", "code": 1011, "reason": "closed"})
        );
    });
    let (event_tx, _event_rx) = mpsc::channel::<EdgeEvent>(16);
    let (out_tx, out_rx) = mpsc::unbounded_channel::<Value>();
    out_tx
        .send(json!({"t": "peer.close", "peer": "peer_old", "code": 1011, "reason": "closed"}))
        .expect("queue outgoing frame");
    let task = tokio::spawn(run_edge_socket(
        EdgeConfig {
            url: format!("ws://{addr}"),
            host_id: "host_edge".into(),
            host_seed: seed,
        },
        event_tx,
        out_rx,
    ));
    tokio::time::timeout(tokio::time::Duration::from_secs(3), server)
        .await
        .expect("server timeout")
        .expect("server task");
    task.abort();
    let _keep_out = out_tx;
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

#[tokio::test]
async fn edge_bridge_relays_pair_hello_and_returns_sealed_frame() {
    use sevn_link::bridge::{read_frame, write_frame};
    use sevn_link_proto::{Frame, HELLO_VERSION, validate_hello};

    let (key_path, sock_path, host_listener, edge_listener, edge_addr) =
        bridge_fixture("bpair").await;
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
        for (expected_id, payload) in [
            ("pair_1", json!({"ok": true, "ct": "Y3Q", "sig": "c2ln"})),
            ("pair_2", json!({"ok": false})),
        ] {
            let request = read_frame(&mut stream)
                .await
                .expect("read pair request")
                .expect("pair request");
            let Frame::EdgeRequest {
                id,
                kind,
                payload: request_payload,
            } = request
            else {
                panic!("expected edge request");
            };
            assert_eq!(kind, "pair.hello");
            assert_eq!(request_payload["peer"], expected_id);
            assert_eq!(request_payload["hello"]["pair_id"], expected_id);
            assert_eq!(request_payload["hello"]["ct"], "Y3Q");
            write_frame(&mut stream, &Frame::EdgeResponse { id, kind, payload })
                .await
                .expect("write pair response");
        }
        let lifecycle = read_frame(&mut stream)
            .await
            .expect("read lifecycle")
            .expect("lifecycle frame");
        let Frame::EdgeRequest { id, kind, payload } = lifecycle else {
            panic!("expected lifecycle request");
        };
        assert_eq!(kind, "pair.cancel");
        assert_eq!(payload["peer"], "pair_1");
        write_frame(
            &mut stream,
            &Frame::EdgeResponse {
                id,
                kind,
                payload: json!({"ok": true}),
            },
        )
        .await
        .expect("write lifecycle response");
    });
    let edge_task = tokio::spawn(async move {
        let (stream, _) = edge_listener.accept().await.expect("edge accept");
        let mut ws = accept_async(stream).await.expect("ws accept");
        edge_hello(&mut ws).await;
        ws.send(Message::Text(
            json!({
                "t": "pair.hello",
                "peer": "pair_1",
                "hello": {"pair_id": "pair_1", "nonce": "bg", "ct": "Y3Q"}
            })
            .to_string()
            .into(),
        ))
        .await
        .expect("pair hello");
        let mut replies = Vec::new();
        while replies.len() < 2 {
            let reply = next_edge_reply(&mut ws).await;
            if reply.get("t").and_then(Value::as_str) == Some("pair.paired")
                || reply.get("t").and_then(Value::as_str) == Some("pair.reject")
            {
                replies.push(reply);
                if replies.len() == 1 {
                    ws.send(Message::Text(
                        json!({
                            "t": "pair.hello",
                            "peer": "pair_2",
                            "hello": {"pair_id": "pair_2", "nonce": "bg", "ct": "Y3Q"}
                        })
                        .to_string()
                        .into(),
                    ))
                    .await
                    .expect("pair hello 2");
                }
            }
        }
        ws.send(Message::Text(
            json!({"t": "pair.cancel", "peer": "pair_1"})
                .to_string()
                .into(),
        ))
        .await
        .expect("pair cancel");
        assert_eq!(
            replies,
            vec![
                json!({"t": "pair.paired", "peer": "pair_1", "ct": "Y3Q", "sig": "c2ln"}),
                json!({"t": "pair.reject", "peer": "pair_2"}),
            ]
        );
    });
    let _child = spawn_bridge_process(&sock_path, &key_path, edge_addr);
    tokio::time::timeout(tokio::time::Duration::from_secs(5), edge_task)
        .await
        .expect("edge task timeout")
        .expect("edge task");
    tokio::time::timeout(tokio::time::Duration::from_secs(5), host_task)
        .await
        .expect("host task timeout")
        .expect("host task");
    let _ = std::fs::remove_file(&sock_path);
    let _ = std::fs::remove_file(&key_path);
}
