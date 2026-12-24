//! TURN credentials and the remote relay adapter (plan 0080 D6, D12).
//!
//! str0m 0.24.1 has no TURN client; this carries the spike's `rtc-turn` 0.21.1 adapter
//! condition (verdict 0002) and the edge credential model (`turn:` UDP/TCP, `turns:` 443).

use std::net::{IpAddr, SocketAddr};
use std::sync::Arc;
use std::time::{Duration, Instant};

use bytes::BytesMut;
use rtc_shared::error::Error as TurnError;
use rtc_shared::turn_framing::TurnStreamDecoder;
use rtc_shared::{TransportContext, TransportMessage, TransportProtocol};
use rtc_turn::client::{Client, ClientConfig, Event};
use rustls::pki_types::ServerName;
use sansio::Protocol;
use serde_json::{Value, json};
use thiserror::Error;
use tokio::io::{AsyncReadExt, AsyncWriteExt, ReadHalf, WriteHalf, split};
use tokio::net::{TcpStream, UdpSocket};
use tokio_rustls::TlsConnector;
use tokio_rustls::client::TlsStream;

pub const MAX_TTL_S: u64 = 3600;

#[derive(Debug, Error, PartialEq, Eq)]
pub enum CredentialsError {
    #[error("invalid TURN response: {0}")]
    Invalid(String),
    #[error("relay allocation failed: {0}")]
    Failed(String),
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct TurnEndpoint {
    pub url: String,
    pub host: String,
    pub port: u16,
    pub secure: bool,
    pub transport: TransportProtocolKind,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum TransportProtocolKind {
    Udp,
    Tcp,
    Tls,
}

impl TurnEndpoint {
    pub fn udp(&self) -> bool {
        self.transport == TransportProtocolKind::Udp
    }

    pub fn tcp(&self) -> bool {
        self.transport == TransportProtocolKind::Tcp
    }

    pub fn tls(&self) -> bool {
        self.transport == TransportProtocolKind::Tls
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct TurnCredentials {
    pub urls: Vec<String>,
    pub username: String,
    pub credential: String,
    pub ttl: u64,
}

impl TurnCredentials {
    /// Parse the edge `/v1/turn` response. Refuses missing credentials, URLs or a TTL
    /// over one hour.
    pub fn from_json(value: &Value) -> Result<Self, CredentialsError> {
        let object = value
            .as_object()
            .ok_or_else(|| CredentialsError::Invalid("response is not an object".into()))?;
        let urls = object
            .get("urls")
            .and_then(Value::as_array)
            .ok_or_else(|| CredentialsError::Invalid("urls missing".into()))?
            .iter()
            .filter_map(Value::as_str)
            .map(str::to_owned)
            .collect::<Vec<_>>();
        if urls.is_empty() {
            return Err(CredentialsError::Invalid("urls empty".into()));
        }
        let username = object
            .get("username")
            .and_then(Value::as_str)
            .filter(|item| !item.is_empty())
            .ok_or_else(|| CredentialsError::Invalid("username missing".into()))?
            .to_owned();
        let credential = object
            .get("credential")
            .and_then(Value::as_str)
            .filter(|item| !item.is_empty())
            .ok_or_else(|| CredentialsError::Invalid("credential missing".into()))?
            .to_owned();
        let ttl = object
            .get("ttl")
            .and_then(Value::as_u64)
            .unwrap_or(MAX_TTL_S);
        if ttl == 0 || ttl > MAX_TTL_S {
            return Err(CredentialsError::Invalid("ttl out of range".into()));
        }
        let parsed = Self {
            urls,
            username,
            credential,
            ttl,
        };
        if parsed.endpoints().is_empty() {
            return Err(CredentialsError::Invalid("no usable urls".into()));
        }
        Ok(parsed)
    }

    pub fn endpoints(&self) -> Vec<TurnEndpoint> {
        self.urls
            .iter()
            .filter_map(|url| parse_endpoint(url).ok())
            .collect()
    }

    /// The WebRTC `iceServers` array carrying these credentials.
    pub fn ice_servers_json(&self) -> Value {
        json!([{
            "urls": self.urls,
            "username": self.username,
            "credential": self.credential,
        }])
    }

    /// D6: remote WebRTC uses relay-only ICE.
    pub fn relay_policy(&self) -> &'static str {
        "relay"
    }
}

fn parse_endpoint(url: &str) -> Result<TurnEndpoint, CredentialsError> {
    let trimmed = url.trim();
    let (secure, rest) = if let Some(rest) = trimmed.strip_prefix("turns:") {
        (true, rest)
    } else if let Some(rest) = trimmed.strip_prefix("turn:") {
        (false, rest)
    } else {
        return Err(CredentialsError::Invalid("turn url scheme".into()));
    };
    let (hostport, query) = rest.split_once('?').unwrap_or((rest, ""));
    let hostport = hostport
        .rsplit_once('@')
        .map(|(_, host)| host)
        .unwrap_or(hostport);
    let (host, port) = if let Some(stripped) = hostport.strip_prefix('[') {
        let (host, rest) = stripped
            .split_once(']')
            .ok_or_else(|| CredentialsError::Invalid("turn url host".into()))?;
        let port = rest
            .strip_prefix(':')
            .ok_or_else(|| CredentialsError::Invalid("turn url port".into()))?
            .parse::<u16>()
            .map_err(|_| CredentialsError::Invalid("turn url port".into()))?;
        (host.to_owned(), port)
    } else {
        let (host, port) = hostport
            .rsplit_once(':')
            .ok_or_else(|| CredentialsError::Invalid("turn url port".into()))?;
        let port = port
            .parse::<u16>()
            .map_err(|_| CredentialsError::Invalid("turn url port".into()))?;
        (host.to_owned(), port)
    };
    if host.is_empty() {
        return Err(CredentialsError::Invalid("turn url host".into()));
    }
    let transport = if secure {
        TransportProtocolKind::Tls
    } else if query.split('&').any(|item| item == "transport=tcp") {
        TransportProtocolKind::Tcp
    } else {
        TransportProtocolKind::Udp
    };
    Ok(TurnEndpoint {
        url: trimmed.to_owned(),
        host,
        port,
        secure,
        transport,
    })
}

// --- The spike's rtc-turn 0.21.1 adapter (verdict 0002 condition) ----------------------------

struct Target {
    secure: bool,
    host: String,
    port: u16,
}

pub struct RelayBringup {
    pub side: TurnSide,
    pub sock: Arc<UdpSocket>,
    pub net_rx: tokio::sync::mpsc::UnboundedReceiver<Vec<u8>>,
    pub tls: bool,
}

pub struct TurnSide {
    client: Client,
    relayed: SocketAddr,
    server: SocketAddr,
    local: SocketAddr,
    udp: Option<Arc<UdpSocket>>,
    tls_write: Option<WriteHalf<TlsStream<TcpStream>>>,
    permitted: Vec<SocketAddr>,
    pending: Vec<SocketAddr>,
}

impl TurnSide {
    pub fn relayed(&self) -> SocketAddr {
        self.relayed
    }

    pub fn local(&self) -> SocketAddr {
        self.local
    }

    pub fn permit(&mut self, peer: SocketAddr) -> Result<(), CredentialsError> {
        if self.permitted.contains(&peer) || self.pending.contains(&peer) {
            return Ok(());
        }
        self.pending.push(peer);
        let created = {
            let mut allocation = self
                .client
                .relay(self.relayed)
                .map_err(|_| CredentialsError::Failed("relay allocation failed".into()))?;
            allocation.create_permission(Instant::now(), peer)
        };
        match created {
            Ok(None) => {
                self.pending.retain(|item| *item != peer);
                self.permitted.push(peer);
                Ok(())
            }
            Ok(Some(_)) => Ok(()),
            Err(_) => {
                self.pending.retain(|item| *item != peer);
                Err(CredentialsError::Failed("relay permission failed".into()))
            }
        }
    }

    pub fn send_payload(&mut self, peer: SocketAddr, bytes: &[u8]) -> Result<(), CredentialsError> {
        if !self.permitted.contains(&peer) {
            self.permit(peer)?;
            return Ok(());
        }
        let sent = {
            let mut allocation = self
                .client
                .relay(self.relayed)
                .map_err(|_| CredentialsError::Failed("relay allocation failed".into()))?;
            allocation.send_to(Instant::now(), bytes, peer)
        };
        if let Err(err) = sent {
            if err == TurnError::ErrNoPermission {
                self.permitted.retain(|item| *item != peer);
                self.permit(peer)?;
                return Ok(());
            }
            return Err(CredentialsError::Failed("relay send failed".into()));
        }
        Ok(())
    }

    pub fn ingest(&mut self, data: &[u8]) -> Result<Vec<(SocketAddr, Vec<u8>)>, CredentialsError> {
        let proto = if self.tls_write.is_some() {
            TransportProtocol::TCP
        } else {
            TransportProtocol::UDP
        };
        if ingest_raw(&mut self.client, self.local, self.server, proto, data).is_err() {
            return Ok(Vec::new());
        }
        let mut inbound = Vec::new();
        while let Some(event) = Protocol::poll_event(&mut self.client) {
            match event {
                Event::DataIndicationOrChannelData(_, peer, bytes) => {
                    inbound.push((peer, bytes.to_vec()));
                }
                Event::CreatePermissionResponse(_, peer) => {
                    self.pending.retain(|item| *item != peer);
                    if !self.permitted.contains(&peer) {
                        self.permitted.push(peer);
                    }
                }
                Event::CreatePermissionError(_, _) => self.pending.clear(),
                Event::AllocateError(_, _) => {
                    return Err(CredentialsError::Failed("relay allocation failed".into()));
                }
                _ => {}
            }
        }
        Ok(inbound)
    }

    pub async fn flush(&mut self) -> Result<(), CredentialsError> {
        let _ = Protocol::handle_timeout(&mut self.client, Instant::now());
        let packets = drain_writes(&mut self.client);
        if let Some(write) = &mut self.tls_write {
            for packet in &packets {
                write
                    .write_all(packet)
                    .await
                    .map_err(|_| CredentialsError::Failed("relay send failed".into()))?;
            }
            if !packets.is_empty() {
                write
                    .flush()
                    .await
                    .map_err(|_| CredentialsError::Failed("relay send failed".into()))?;
            }
        } else if let Some(sock) = &self.udp {
            for packet in &packets {
                sock.send(packet)
                    .await
                    .map_err(|_| CredentialsError::Failed("relay send failed".into()))?;
            }
        }
        Ok(())
    }
}

/// Allocate one relay using the edge credentials, trying each URL in order until one works.
pub async fn allocate(
    credentials: &TurnCredentials,
    prefer: Option<TurnEndpoint>,
) -> Result<RelayBringup, CredentialsError> {
    let endpoints = match prefer {
        Some(value) => vec![value],
        None => credentials.endpoints(),
    };
    if endpoints.is_empty() {
        return Err(CredentialsError::Invalid("no usable urls".into()));
    }
    let mut last_error = CredentialsError::Failed("relay allocation failed".into());
    for endpoint in endpoints {
        let target = Target {
            secure: endpoint.secure,
            host: endpoint.host.clone(),
            port: endpoint.port,
        };
        let result = if target.secure {
            allocate_tls(
                &target,
                credentials.username.clone(),
                credentials.credential.clone(),
            )
            .await
        } else {
            allocate_udp(
                &target,
                credentials.username.clone(),
                credentials.credential.clone(),
            )
            .await
        };
        match result {
            Ok(bringup) => return Ok(bringup),
            Err(error) => last_error = error,
        }
    }
    Err(last_error)
}

async fn allocate_udp(
    target: &Target,
    username: String,
    password: String,
) -> Result<RelayBringup, CredentialsError> {
    let server = resolve(target).await?;
    let sock = UdpSocket::bind("0.0.0.0:0")
        .await
        .map_err(|_| CredentialsError::Failed("relay allocation failed".into()))?;
    sock.connect(server)
        .await
        .map_err(|_| CredentialsError::Failed("relay allocation failed".into()))?;
    let local = sock
        .local_addr()
        .map_err(|_| CredentialsError::Failed("relay allocation failed".into()))?;
    let mut client = make_client(local, server, username, password, TransportProtocol::UDP)?;
    client
        .allocate(Instant::now())
        .map_err(|_| CredentialsError::Failed("relay allocation failed".into()))?;
    let sock = Arc::new(sock);
    let relayed = wait_udp(&mut client, &sock, local, server).await?;
    let (tx, net_rx) = tokio::sync::mpsc::unbounded_channel();
    drop(tx);
    Ok(RelayBringup {
        side: TurnSide {
            client,
            relayed,
            server,
            local,
            udp: Some(Arc::clone(&sock)),
            tls_write: None,
            permitted: Vec::new(),
            pending: Vec::new(),
        },
        sock,
        net_rx,
        tls: false,
    })
}

async fn wait_udp(
    client: &mut Client,
    sock: &UdpSocket,
    local: SocketAddr,
    server: SocketAddr,
) -> Result<SocketAddr, CredentialsError> {
    let deadline = Instant::now() + Duration::from_secs(15);
    let mut buf = vec![0_u8; 2048];
    loop {
        let packets = drain_writes(client);
        for packet in &packets {
            sock.send(packet)
                .await
                .map_err(|_| CredentialsError::Failed("relay allocation failed".into()))?;
        }
        if let Some(addr) = poll_alloc(client)? {
            return Ok(addr);
        }
        let left = deadline.saturating_duration_since(Instant::now());
        if left.is_zero() {
            return Err(CredentialsError::Failed("relay allocation failed".into()));
        }
        match tokio::time::timeout(left.min(Duration::from_millis(200)), sock.recv(&mut buf)).await
        {
            Ok(Ok(size)) => {
                let _ = ingest_raw(client, local, server, TransportProtocol::UDP, &buf[..size]);
            }
            Ok(Err(_)) => return Err(CredentialsError::Failed("relay allocation failed".into())),
            Err(_) => {
                let _ = Protocol::handle_timeout(client, Instant::now());
            }
        }
    }
}

async fn allocate_tls(
    target: &Target,
    username: String,
    password: String,
) -> Result<RelayBringup, CredentialsError> {
    let server = resolve(target).await?;
    let tcp = TcpStream::connect(server)
        .await
        .map_err(|_| CredentialsError::Failed("relay tls failed".into()))?;
    tcp.set_nodelay(true)
        .map_err(|_| CredentialsError::Failed("relay tls failed".into()))?;
    let local = tcp
        .local_addr()
        .map_err(|_| CredentialsError::Failed("relay tls failed".into()))?;
    let name = ServerName::try_from(target.host.clone())
        .map_err(|_| CredentialsError::Failed("relay tls failed".into()))?;
    let connector = TlsConnector::from(Arc::new(tls_config()?));
    let mut stream = connector
        .connect(name, tcp)
        .await
        .map_err(|_| CredentialsError::Failed("relay tls failed".into()))?;
    let mut client = make_client(local, server, username, password, TransportProtocol::TCP)?;
    client
        .allocate(Instant::now())
        .map_err(|_| CredentialsError::Failed("relay allocation failed".into()))?;
    let mut decoder = TurnStreamDecoder::new();
    let mut buf = vec![0_u8; 8192];
    let deadline = Instant::now() + Duration::from_secs(15);
    let mut read_bytes = 0_usize;
    let relayed = loop {
        write_tls(&mut client, &mut stream).await?;
        if let Some(addr) = poll_alloc(&mut client)? {
            break addr;
        }
        let left = deadline.saturating_duration_since(Instant::now());
        if left.is_zero() {
            let reason = if read_bytes == 0 {
                "relay tls failed"
            } else {
                "relay allocation failed"
            };
            return Err(CredentialsError::Failed(reason.into()));
        }
        match tokio::time::timeout(left.min(Duration::from_millis(200)), stream.read(&mut buf))
            .await
        {
            Ok(Ok(0)) | Ok(Err(_)) => {
                return Err(CredentialsError::Failed("relay allocation failed".into()));
            }
            Ok(Ok(size)) => {
                read_bytes = read_bytes.saturating_add(size);
                decoder.extend_from_slice(&buf[..size]);
                while let Some(frame) = decoder
                    .next_message()
                    .map_err(|_| CredentialsError::Failed("relay allocation failed".into()))?
                {
                    let _ = ingest_raw(&mut client, local, server, TransportProtocol::TCP, &frame);
                }
            }
            Err(_) => {
                let _ = Protocol::handle_timeout(&mut client, Instant::now());
            }
        }
    };
    let (read, write) = split(stream);
    let (tx, net_rx) = tokio::sync::mpsc::unbounded_channel();
    tokio::spawn(read_tls(read, decoder, tx));
    let sock = Arc::new(
        UdpSocket::bind("127.0.0.1:0")
            .await
            .map_err(|_| CredentialsError::Failed("relay allocation failed".into()))?,
    );
    Ok(RelayBringup {
        side: TurnSide {
            client,
            relayed,
            server,
            local,
            udp: None,
            tls_write: Some(write),
            permitted: Vec::new(),
            pending: Vec::new(),
        },
        sock,
        net_rx,
        tls: true,
    })
}

async fn write_tls(
    client: &mut Client,
    stream: &mut TlsStream<TcpStream>,
) -> Result<(), CredentialsError> {
    let packets = drain_writes(client);
    for packet in &packets {
        stream
            .write_all(packet)
            .await
            .map_err(|_| CredentialsError::Failed("relay allocation failed".into()))?;
    }
    if !packets.is_empty() {
        stream
            .flush()
            .await
            .map_err(|_| CredentialsError::Failed("relay allocation failed".into()))?;
    }
    Ok(())
}

async fn read_tls(
    mut read: ReadHalf<TlsStream<TcpStream>>,
    mut decoder: TurnStreamDecoder,
    tx: tokio::sync::mpsc::UnboundedSender<Vec<u8>>,
) {
    let mut buf = vec![0_u8; 8192];
    loop {
        match read.read(&mut buf).await {
            Ok(0) | Err(_) => break,
            Ok(size) => {
                decoder.extend_from_slice(&buf[..size]);
                loop {
                    match decoder.next_message() {
                        Ok(Some(frame)) => {
                            if tx.send(frame).is_err() {
                                return;
                            }
                        }
                        Ok(None) => break,
                        Err(_) => return,
                    }
                }
            }
        }
    }
}

fn make_client(
    local: SocketAddr,
    server: SocketAddr,
    username: String,
    password: String,
    proto: TransportProtocol,
) -> Result<Client, CredentialsError> {
    let provider = rtc_turn::crypto::default_provider()
        .map_err(|_| CredentialsError::Failed("relay allocation failed".into()))?;
    Client::new(
        ClientConfig {
            stun_serv_addr: String::new(),
            turn_serv_addr: server.to_string(),
            local_addr: local,
            transport_protocol: proto,
            username,
            password,
            realm: String::new(),
            software: String::new(),
            rto_in_ms: 0,
            allocation_refresh_interval_cap: None,
        },
        provider,
    )
    .map_err(|_| CredentialsError::Failed("relay allocation failed".into()))
}

fn drain_writes(client: &mut Client) -> Vec<BytesMut> {
    let _ = Protocol::handle_timeout(client, Instant::now());
    let mut packets = Vec::new();
    while let Some(transmit) = Protocol::poll_write(client) {
        packets.push(transmit.message);
    }
    packets
}

fn poll_alloc(client: &mut Client) -> Result<Option<SocketAddr>, CredentialsError> {
    while let Some(event) = Protocol::poll_event(client) {
        match event {
            Event::AllocateResponse(_, addr) => return Ok(Some(addr)),
            Event::AllocateError(_, _) | Event::TransactionTimeout(_) => {
                return Err(CredentialsError::Failed("relay allocation failed".into()));
            }
            _ => {}
        }
    }
    Ok(None)
}

fn ingest_raw(
    client: &mut Client,
    local: SocketAddr,
    server: SocketAddr,
    proto: TransportProtocol,
    data: &[u8],
) -> Result<(), CredentialsError> {
    Protocol::handle_read(
        client,
        TransportMessage {
            now: Instant::now(),
            transport: TransportContext {
                local_addr: local,
                peer_addr: server,
                transport_protocol: proto,
                ecn: None,
            },
            message: BytesMut::from(data),
        },
    )
    .map_err(|_| CredentialsError::Failed("relay allocation failed".into()))
}

async fn resolve(target: &Target) -> Result<SocketAddr, CredentialsError> {
    let addrs = tokio::net::lookup_host((target.host.as_str(), target.port))
        .await
        .map_err(|_| CredentialsError::Failed("relay dns failed".into()))?;
    for addr in addrs {
        if addr.ip() == IpAddr::V4(std::net::Ipv4Addr::UNSPECIFIED) {
            continue;
        }
        if addr.is_ipv4() {
            return Ok(addr);
        }
    }
    Err(CredentialsError::Failed("relay dns failed".into()))
}

fn tls_config() -> Result<rustls::ClientConfig, CredentialsError> {
    let provider = rustls::crypto::aws_lc_rs::default_provider();
    let _ = provider.clone().install_default();
    let mut roots = rustls::RootCertStore::empty();
    roots.extend(webpki_roots::TLS_SERVER_ROOTS.iter().cloned());
    Ok(
        rustls::ClientConfig::builder_with_provider(Arc::new(provider))
            .with_safe_default_protocol_versions()
            .map_err(|_| CredentialsError::Failed("relay tls config".into()))?
            .with_root_certificates(roots)
            .with_no_client_auth(),
    )
}
