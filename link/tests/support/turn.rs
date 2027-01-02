//! In-process relaying TURN server for integration tests only.

use std::collections::{HashMap, HashSet};
use std::net::{IpAddr, Ipv4Addr, SocketAddr};
use std::sync::Arc;
use std::sync::atomic::{AtomicUsize, Ordering};

use serde_json::json;
use sevn_link::turn::TurnCredentials;
use tokio::net::UdpSocket;

const MAGIC: u32 = 0x2112_a442;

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

fn attributes(request: &[u8]) -> Vec<(u16, Vec<u8>)> {
    let mut out = Vec::new();
    let mut offset = 20;
    while offset + 4 <= request.len() {
        let kind = u16::from_be_bytes([request[offset], request[offset + 1]]);
        let len = u16::from_be_bytes([request[offset + 2], request[offset + 3]]) as usize;
        let start = offset + 4;
        let end = start.saturating_add(len).min(request.len());
        if end < start {
            break;
        }
        out.push((kind, request[start..end].to_vec()));
        offset = start + ((len + 3) & !3);
    }
    out
}

fn attr(attrs: &[(u16, Vec<u8>)], kind: u16) -> Option<&[u8]> {
    attrs
        .iter()
        .find(|(item, _)| *item == kind)
        .map(|(_, value)| value.as_slice())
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
    out.extend_from_slice(&MAGIC.to_be_bytes());
    if request.len() >= 20 {
        out.extend_from_slice(&request[8..20]);
    } else {
        out.extend_from_slice(&[0_u8; 12]);
    }
    out.extend_from_slice(&body);
    out
}

fn stun_indication(method: u16, attrs: &[(u16, Vec<u8>)]) -> Vec<u8> {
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
    out.extend_from_slice(&stun_type(method, 1).to_be_bytes());
    out.extend_from_slice(&(body.len() as u16).to_be_bytes());
    out.extend_from_slice(&MAGIC.to_be_bytes());
    out.extend_from_slice(&[0_u8; 12]);
    out.extend_from_slice(&body);
    out
}

fn xor_address(ip: Ipv4Addr, port: u16) -> Vec<u8> {
    let mut out = Vec::with_capacity(8);
    out.push(0);
    out.push(1);
    out.extend_from_slice(&(port ^ (MAGIC >> 16) as u16).to_be_bytes());
    let ip_u32 = u32::from_be_bytes(ip.octets());
    out.extend_from_slice(&(ip_u32 ^ MAGIC).to_be_bytes());
    out
}

fn parse_xor_address(value: &[u8]) -> Option<SocketAddr> {
    if value.len() < 8 || value[0] != 0 || value[1] != 1 {
        return None;
    }
    let port = u16::from_be_bytes([value[2], value[3]]) ^ (MAGIC >> 16) as u16;
    let ip = u32::from_be_bytes([value[4], value[5], value[6], value[7]]) ^ MAGIC;
    Some(SocketAddr::new(
        IpAddr::V4(Ipv4Addr::from(ip.to_be_bytes())),
        port,
    ))
}

struct Allocation {
    relay: Arc<UdpSocket>,
    permissions: HashSet<SocketAddr>,
}

pub struct TestTurnServer {
    pub addr: SocketAddr,
    pub allocations: Arc<AtomicUsize>,
    task: tokio::task::JoinHandle<()>,
}

impl Drop for TestTurnServer {
    fn drop(&mut self) {
        self.task.abort();
    }
}

impl TestTurnServer {
    pub async fn start() -> Self {
        let sock = UdpSocket::bind("127.0.0.1:0")
            .await
            .expect("bind test TURN");
        let addr = sock.local_addr().expect("test TURN addr");
        let server = Arc::new(sock);
        let allocations = Arc::new(AtomicUsize::new(0));
        let count = Arc::clone(&allocations);
        let task = tokio::spawn(async move {
            let mut table: HashMap<SocketAddr, Allocation> = HashMap::new();
            let mut buf = vec![0_u8; 4096];
            loop {
                let Ok((size, client)) = server.recv_from(&mut buf).await else {
                    return;
                };
                let request = &buf[..size];
                if request.len() < 20 {
                    continue;
                }
                let (method, class) =
                    decode_stun_type(u16::from_be_bytes([request[0], request[1]]));
                let attrs = attributes(request);
                if class == 1 {
                    if method == 0x006 {
                        let Some(peer) = attr(&attrs, 0x0012).and_then(parse_xor_address) else {
                            continue;
                        };
                        let Some(data) = attr(&attrs, 0x0013) else {
                            continue;
                        };
                        let Some(allocation) = table.get(&client) else {
                            continue;
                        };
                        if !allocation.permissions.contains(&peer) {
                            continue;
                        }
                        let _ = allocation.relay.send_to(data, peer).await;
                    }
                    continue;
                }
                if class != 0 {
                    continue;
                }
                let reply = match method {
                    0x003 => {
                        if attr(&attrs, 0x0006).is_none() {
                            Some(stun_response(
                                request,
                                0x003,
                                3,
                                &[
                                    (0x0009, vec![0, 0, 4, 1]),
                                    (0x0014, b"sevn".to_vec()),
                                    (0x0015, b"testnonce".to_vec()),
                                ],
                            ))
                        } else {
                            let relay = Arc::new(
                                UdpSocket::bind("127.0.0.1:0")
                                    .await
                                    .expect("bind relay socket"),
                            );
                            let relay_addr = relay.local_addr().expect("relay addr");
                            let count = Arc::clone(&count);
                            count.fetch_add(1, Ordering::SeqCst);
                            let server_sock = Arc::clone(&server);
                            let reader_relay = Arc::clone(&relay);
                            tokio::spawn(async move {
                                let mut inbound = vec![0_u8; 16 * 1024];
                                loop {
                                    let Ok((size, peer)) =
                                        reader_relay.recv_from(&mut inbound).await
                                    else {
                                        return;
                                    };
                                    let pair = match peer.ip() {
                                        IpAddr::V4(ip) => xor_address(ip, peer.port()),
                                        IpAddr::V6(_) => continue,
                                    };
                                    let indication = stun_indication(
                                        0x007,
                                        &[(0x0012, pair), (0x0013, inbound[..size].to_vec())],
                                    );
                                    let _ = server_sock.send_to(&indication, client).await;
                                }
                            });
                            table.insert(
                                client,
                                Allocation {
                                    relay,
                                    permissions: HashSet::new(),
                                },
                            );
                            let mapped = match client.ip() {
                                IpAddr::V4(ip) => xor_address(ip, client.port()),
                                IpAddr::V6(_) => continue,
                            };
                            let pair = match relay_addr.ip() {
                                IpAddr::V4(ip) => xor_address(ip, relay_addr.port()),
                                IpAddr::V6(_) => continue,
                            };
                            Some(stun_response(
                                request,
                                0x003,
                                2,
                                &[
                                    (0x0016, pair),
                                    (0x0020, mapped),
                                    (0x000d, 600_u32.to_be_bytes().to_vec()),
                                ],
                            ))
                        }
                    }
                    0x008 => {
                        if let Some(allocation) = table.get_mut(&client) {
                            for (kind, value) in &attrs {
                                if *kind == 0x0012
                                    && let Some(peer) = parse_xor_address(value)
                                {
                                    allocation.permissions.insert(peer);
                                }
                            }
                        }
                        Some(stun_response(request, 0x008, 2, &[]))
                    }
                    0x004 => Some(stun_response(
                        request,
                        0x004,
                        2,
                        &[(0x000d, 600_u32.to_be_bytes().to_vec())],
                    )),
                    0x001 => {
                        let mapped = match client.ip() {
                            IpAddr::V4(ip) => xor_address(ip, client.port()),
                            IpAddr::V6(_) => continue,
                        };
                        Some(stun_response(request, 0x001, 2, &[(0x0020, mapped)]))
                    }
                    _ => None,
                };
                if let Some(reply) = reply {
                    let _ = server.send_to(&reply, client).await;
                }
            }
        });
        Self {
            addr,
            allocations,
            task,
        }
    }

    pub fn credentials(&self, username: &str, credential: &str) -> TurnCredentials {
        TurnCredentials::from_json(&json!({
            "urls": [format!("turn:127.0.0.1:{}?transport=udp", self.addr.port())],
            "username": username,
            "credential": credential,
            "ttl": 3600
        }))
        .expect("test TURN credentials")
    }
}
