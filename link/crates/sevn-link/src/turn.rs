//! TURN credentials and the remote relay adapter (plan 0080 D6, D12).
//!
//! str0m 0.24.1 has no TURN client; this carries the spike's `rtc-turn` 0.21.1 adapter
//! condition (verdict 0002) and the edge credential model (`turn:` UDP/TCP, `turns:` 443).

use std::collections::{HashMap, VecDeque};
use std::io;
use std::net::SocketAddr;
use std::pin::Pin;
use std::sync::Arc;
use std::task::{Context, Poll};
use std::time::{Duration, Instant};

use bytes::BytesMut;
use futures_util::stream::{FuturesUnordered, StreamExt};
use rtc_shared::error::Error as TurnError;
use rtc_shared::turn_framing::TurnStreamDecoder;
use rtc_shared::{TransportContext, TransportMessage, TransportProtocol};
use rtc_turn::client::{Client, ClientConfig, Event};
use rustls::pki_types::ServerName;
use sansio::Protocol;
use serde_json::{Value, json};
use thiserror::Error;
use tokio::io::{
    AsyncRead, AsyncReadExt, AsyncWrite, AsyncWriteExt, ReadBuf, ReadHalf, WriteHalf, split,
};
use tokio::net::{TcpStream, UdpSocket};
use tokio_rustls::TlsConnector;
use tokio_rustls::client::TlsStream;

pub const MAX_TTL_S: u64 = 3600;
/// Total allocation budget shared by every TURN URL and resolved address, below the browser's
/// 15 second edge ICE/handshake timer.
pub const ALLOCATION_TIMEOUT: Duration = Duration::from_secs(8);
/// Bound queued relay payloads while a CreatePermission transaction is in flight.
const MAX_QUEUED_RELAY_PACKETS: usize = 64;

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

#[derive(Clone, PartialEq, Eq)]
pub struct TurnCredentials {
    pub urls: Vec<String>,
    pub username: String,
    pub credential: String,
    pub ttl: u64,
}

impl std::fmt::Debug for TurnCredentials {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("TurnCredentials")
            .field("urls", &self.urls)
            .field("username", &"<redacted>")
            .field("credential", &"<redacted>")
            .field("ttl", &self.ttl)
            .finish()
    }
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
    host: String,
    port: u16,
}

pub struct RelayBringup {
    pub side: TurnSide,
    pub sock: Arc<UdpSocket>,
    pub net_rx: tokio::sync::mpsc::UnboundedReceiver<Vec<u8>>,
    /// True for stream transports (TURN over TCP or TLS) whose frames arrive on `net_rx`.
    pub stream: bool,
}

enum RelayStream {
    Tcp(TcpStream),
    Tls(Box<TlsStream<TcpStream>>),
}

impl AsyncRead for RelayStream {
    fn poll_read(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        buf: &mut ReadBuf<'_>,
    ) -> Poll<io::Result<()>> {
        match &mut *self {
            RelayStream::Tcp(stream) => Pin::new(stream).poll_read(cx, buf),
            RelayStream::Tls(stream) => Pin::new(stream.as_mut()).poll_read(cx, buf),
        }
    }
}

impl AsyncWrite for RelayStream {
    fn poll_write(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        buf: &[u8],
    ) -> Poll<Result<usize, io::Error>> {
        match &mut *self {
            RelayStream::Tcp(stream) => Pin::new(stream).poll_write(cx, buf),
            RelayStream::Tls(stream) => Pin::new(stream.as_mut()).poll_write(cx, buf),
        }
    }

    fn poll_flush(mut self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<Result<(), io::Error>> {
        match &mut *self {
            RelayStream::Tcp(stream) => Pin::new(stream).poll_flush(cx),
            RelayStream::Tls(stream) => Pin::new(stream.as_mut()).poll_flush(cx),
        }
    }

    fn poll_shutdown(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
    ) -> Poll<Result<(), io::Error>> {
        match &mut *self {
            RelayStream::Tcp(stream) => Pin::new(stream).poll_shutdown(cx),
            RelayStream::Tls(stream) => Pin::new(stream.as_mut()).poll_shutdown(cx),
        }
    }
}

type RelayWrite = WriteHalf<RelayStream>;

pub struct TurnSide {
    client: Client,
    relayed: SocketAddr,
    server: SocketAddr,
    local: SocketAddr,
    udp: Option<Arc<UdpSocket>>,
    stream_write: Option<RelayWrite>,
    stream_task: Option<tokio::task::JoinHandle<()>>,
    permitted: Vec<SocketAddr>,
    pending: Vec<SocketAddr>,
    pending_tx: HashMap<[u8; 12], SocketAddr>,
    queued: VecDeque<(SocketAddr, Vec<u8>)>,
}

impl Drop for TurnSide {
    fn drop(&mut self) {
        if let Some(task) = self.stream_task.take() {
            task.abort();
        }
    }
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
            Ok(Some(tid)) => {
                self.pending_tx.insert(tid.0, peer);
                Ok(())
            }
            Ok(None) => {
                self.pending.retain(|item| *item != peer);
                if !self.permitted.contains(&peer) {
                    self.permitted.push(peer);
                }
                Ok(())
            }
            Err(_) => {
                self.pending.retain(|item| *item != peer);
                Err(CredentialsError::Failed("relay permission failed".into()))
            }
        }
    }

    fn queue_payload(&mut self, peer: SocketAddr, bytes: &[u8]) {
        if self.queued.len() >= MAX_QUEUED_RELAY_PACKETS {
            self.queued.pop_front();
        }
        self.queued.push_back((peer, bytes.to_vec()));
    }

    fn send_now(&mut self, peer: SocketAddr, bytes: &[u8]) -> Result<bool, CredentialsError> {
        let sent = {
            let mut allocation = self
                .client
                .relay(self.relayed)
                .map_err(|_| CredentialsError::Failed("relay allocation failed".into()))?;
            allocation.send_to(Instant::now(), bytes, peer)
        };
        match sent {
            Ok(()) => Ok(true),
            Err(TurnError::ErrNoPermission) => Ok(false),
            Err(_) => Err(CredentialsError::Failed("relay send failed".into())),
        }
    }

    pub fn send_payload(&mut self, peer: SocketAddr, bytes: &[u8]) -> Result<(), CredentialsError> {
        if !self.permitted.contains(&peer) {
            self.permit(peer)?;
        }
        if self.permitted.contains(&peer) && self.send_now(peer, bytes)? {
            return Ok(());
        }
        if self.permitted.contains(&peer) {
            // rtc-turn dropped the permission map entry; recreate it before queueing.
            self.permitted.retain(|item| *item != peer);
            self.permit(peer)?;
            if self.permitted.contains(&peer) && self.send_now(peer, bytes)? {
                return Ok(());
            }
            self.permitted.retain(|item| *item != peer);
        }
        self.queue_payload(peer, bytes);
        Ok(())
    }

    fn drain_events(
        &mut self,
        inbound: &mut Vec<(SocketAddr, Vec<u8>)>,
    ) -> Result<Vec<SocketAddr>, CredentialsError> {
        let mut newly_permitted = Vec::new();
        while let Some(event) = Protocol::poll_event(&mut self.client) {
            match event {
                Event::DataIndicationOrChannelData(_, peer, bytes) => {
                    inbound.push((peer, bytes.to_vec()));
                }
                Event::CreatePermissionResponse(tid, peer) => {
                    self.pending_tx.remove(&tid.0);
                    self.pending.retain(|item| *item != peer);
                    if !self.permitted.contains(&peer) {
                        self.permitted.push(peer);
                    }
                    if !newly_permitted.contains(&peer) {
                        newly_permitted.push(peer);
                    }
                }
                Event::CreatePermissionError(tid, _) => {
                    if let Some(peer) = self.pending_tx.remove(&tid.0) {
                        self.pending.retain(|item| *item != peer);
                        self.queued.retain(|(target, _)| *target != peer);
                    } else {
                        self.pending_tx.clear();
                        self.pending.clear();
                        self.queued.clear();
                    }
                }
                Event::TransactionTimeout(tid) => {
                    if let Some(peer) = self.pending_tx.remove(&tid.0) {
                        self.pending.retain(|item| *item != peer);
                        self.queued.retain(|(target, _)| *target != peer);
                    }
                }
                Event::AllocateError(_, _) => {
                    return Err(CredentialsError::Failed("relay allocation failed".into()));
                }
                _ => {}
            }
        }
        Ok(newly_permitted)
    }

    fn flush_queued(&mut self, peer: SocketAddr) -> Result<(), CredentialsError> {
        while let Some(index) = self.queued.iter().position(|(target, _)| *target == peer) {
            let Some((_, bytes)) = self.queued.remove(index) else {
                break;
            };
            if self.send_now(peer, &bytes)? {
                continue;
            }
            self.permitted.retain(|item| *item != peer);
            self.permit(peer)?;
            let reinsert = index.min(self.queued.len());
            self.queued.insert(reinsert, (peer, bytes));
            if !self.permitted.contains(&peer) {
                break;
            }
        }
        Ok(())
    }

    pub fn ingest(&mut self, data: &[u8]) -> Result<Vec<(SocketAddr, Vec<u8>)>, CredentialsError> {
        let proto = if self.stream_write.is_some() {
            TransportProtocol::TCP
        } else {
            TransportProtocol::UDP
        };
        if ingest_raw(&mut self.client, self.local, self.server, proto, data).is_err() {
            return Ok(Vec::new());
        }
        let mut inbound = Vec::new();
        let newly_permitted = self.drain_events(&mut inbound)?;
        for peer in newly_permitted {
            self.flush_queued(peer)?;
        }
        Ok(inbound)
    }

    pub async fn flush(&mut self) -> Result<(), CredentialsError> {
        let mut packets = drain_writes(&mut self.client);
        let mut inbound = Vec::new();
        let newly_permitted = self.drain_events(&mut inbound)?;
        for peer in newly_permitted {
            self.flush_queued(peer)?;
        }
        packets.extend(drain_writes(&mut self.client));
        if let Some(write) = &mut self.stream_write {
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

/// Allocate one relay using the edge credentials. Every URL and resolved address races within
/// one shared, bounded deadline.
pub async fn allocate(
    credentials: &TurnCredentials,
    prefer: Option<TurnEndpoint>,
) -> Result<RelayBringup, CredentialsError> {
    allocate_with_timeout(credentials, prefer, ALLOCATION_TIMEOUT).await
}

/// Bound a requested allocation timeout to [`ALLOCATION_TIMEOUT`].
pub fn allocation_timeout(requested: Duration) -> Duration {
    requested.min(ALLOCATION_TIMEOUT)
}

/// Allocate one relay using the edge credentials within `timeout` (capped by
/// [`ALLOCATION_TIMEOUT`]).
pub async fn allocate_with_timeout(
    credentials: &TurnCredentials,
    prefer: Option<TurnEndpoint>,
    timeout: Duration,
) -> Result<RelayBringup, CredentialsError> {
    let endpoints = match prefer {
        Some(value) => vec![value],
        None => credentials.endpoints(),
    };
    if endpoints.is_empty() {
        return Err(CredentialsError::Invalid("no usable urls".into()));
    }
    let deadline = Instant::now() + allocation_timeout(timeout);
    let mut attempts = FuturesUnordered::new();
    for endpoint in endpoints {
        attempts.push(allocate_endpoint(
            endpoint,
            credentials.username.clone(),
            credentials.credential.clone(),
            deadline,
        ));
    }
    let mut last_error = CredentialsError::Failed("relay allocation failed".into());
    loop {
        let left = deadline.saturating_duration_since(Instant::now());
        if left.is_zero() {
            break;
        }
        match tokio::time::timeout(left, attempts.next()).await {
            Ok(Some(Ok(bringup))) => return Ok(bringup),
            Ok(Some(Err(error))) => last_error = error,
            Ok(None) | Err(_) => break,
        }
    }
    Err(last_error)
}

async fn allocate_endpoint(
    endpoint: TurnEndpoint,
    username: String,
    password: String,
    deadline: Instant,
) -> Result<RelayBringup, CredentialsError> {
    let target = Target {
        host: endpoint.host.clone(),
        port: endpoint.port,
    };
    let remaining = deadline.saturating_duration_since(Instant::now());
    if remaining.is_zero() {
        return Err(CredentialsError::Failed("relay allocation failed".into()));
    }
    let addresses = tokio::time::timeout(remaining, resolve(&target))
        .await
        .map_err(|_| CredentialsError::Failed("relay dns failed".into()))??;
    let mut attempts = FuturesUnordered::new();
    for server in addresses {
        let target = Target {
            host: target.host.clone(),
            port: target.port,
        };
        let username = username.clone();
        let password = password.clone();
        let transport = endpoint.transport;
        attempts.push(async move {
            match transport {
                TransportProtocolKind::Tls => {
                    allocate_stream(&target, username, password, true, server, deadline).await
                }
                TransportProtocolKind::Tcp => {
                    allocate_stream(&target, username, password, false, server, deadline).await
                }
                TransportProtocolKind::Udp => {
                    allocate_udp(username, password, server, deadline).await
                }
            }
        });
    }
    let mut last_error = CredentialsError::Failed("relay allocation failed".into());
    while let Some(result) = attempts.next().await {
        match result {
            Ok(bringup) => return Ok(bringup),
            Err(error) => last_error = error,
        }
    }
    Err(last_error)
}

async fn allocate_udp(
    username: String,
    password: String,
    server: SocketAddr,
    deadline: Instant,
) -> Result<RelayBringup, CredentialsError> {
    let bind_addr = if server.is_ipv4() {
        "0.0.0.0:0"
    } else {
        "[::]:0"
    };
    let sock = UdpSocket::bind(bind_addr)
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
    let relayed = wait_udp(&mut client, &sock, local, server, deadline).await?;
    let (tx, net_rx) = tokio::sync::mpsc::unbounded_channel();
    drop(tx);
    Ok(RelayBringup {
        side: TurnSide {
            client,
            relayed,
            server,
            local,
            udp: Some(Arc::clone(&sock)),
            stream_write: None,
            stream_task: None,
            permitted: Vec::new(),
            pending: Vec::new(),
            pending_tx: HashMap::new(),
            queued: VecDeque::new(),
        },
        sock,
        net_rx,
        stream: false,
    })
}

async fn wait_udp(
    client: &mut Client,
    sock: &UdpSocket,
    local: SocketAddr,
    server: SocketAddr,
    deadline: Instant,
) -> Result<SocketAddr, CredentialsError> {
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

async fn allocate_stream(
    target: &Target,
    username: String,
    password: String,
    secure: bool,
    server: SocketAddr,
    deadline: Instant,
) -> Result<RelayBringup, CredentialsError> {
    let connect_left = deadline.saturating_duration_since(Instant::now());
    if connect_left.is_zero() {
        return Err(CredentialsError::Failed("relay allocation failed".into()));
    }
    let tcp = tokio::time::timeout(connect_left, TcpStream::connect(server))
        .await
        .map_err(|_| CredentialsError::Failed("relay allocation failed".into()))?
        .map_err(|_| CredentialsError::Failed("relay allocation failed".into()))?;
    tcp.set_nodelay(true)
        .map_err(|_| CredentialsError::Failed("relay allocation failed".into()))?;
    let local = tcp
        .local_addr()
        .map_err(|_| CredentialsError::Failed("relay allocation failed".into()))?;
    let stream = if secure {
        let name = ServerName::try_from(target.host.clone())
            .map_err(|_| CredentialsError::Failed("relay tls failed".into()))?;
        let connector = TlsConnector::from(Arc::new(tls_config()?));
        let handshake_left = deadline.saturating_duration_since(Instant::now());
        if handshake_left.is_zero() {
            return Err(CredentialsError::Failed("relay allocation failed".into()));
        }
        let tls = tokio::time::timeout(handshake_left, connector.connect(name, tcp))
            .await
            .map_err(|_| CredentialsError::Failed("relay tls failed".into()))?
            .map_err(|_| CredentialsError::Failed("relay tls failed".into()))?;
        RelayStream::Tls(Box::new(tls))
    } else {
        RelayStream::Tcp(tcp)
    };
    let mut client = make_client(local, server, username, password, TransportProtocol::TCP)?;
    client
        .allocate(Instant::now())
        .map_err(|_| CredentialsError::Failed("relay allocation failed".into()))?;
    let (mut read, mut write) = split(stream);
    let mut decoder = TurnStreamDecoder::new();
    let mut buf = vec![0_u8; 8192];
    let mut read_bytes = 0_usize;
    let relayed = loop {
        write_stream(&mut client, &mut write).await?;
        if let Some(addr) = poll_alloc(&mut client)? {
            break addr;
        }
        let left = deadline.saturating_duration_since(Instant::now());
        if left.is_zero() {
            let reason = if read_bytes == 0 {
                "relay stream failed"
            } else {
                "relay allocation failed"
            };
            return Err(CredentialsError::Failed(reason.into()));
        }
        match tokio::time::timeout(left.min(Duration::from_millis(200)), read.read(&mut buf)).await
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
    let sock_addr = if server.is_ipv4() {
        "127.0.0.1:0"
    } else {
        "[::1]:0"
    };
    let sock = Arc::new(
        UdpSocket::bind(sock_addr)
            .await
            .map_err(|_| CredentialsError::Failed("relay allocation failed".into()))?,
    );
    let (tx, net_rx) = tokio::sync::mpsc::unbounded_channel();
    let stream_task = tokio::spawn(read_stream(read, decoder, tx));
    Ok(RelayBringup {
        side: TurnSide {
            client,
            relayed,
            server,
            local,
            udp: None,
            stream_write: Some(write),
            stream_task: Some(stream_task),
            permitted: Vec::new(),
            pending: Vec::new(),
            pending_tx: HashMap::new(),
            queued: VecDeque::new(),
        },
        sock,
        net_rx,
        stream: true,
    })
}

async fn write_stream<W: AsyncWrite + Unpin>(
    client: &mut Client,
    stream: &mut W,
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

async fn read_stream(
    mut read: ReadHalf<RelayStream>,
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

async fn resolve(target: &Target) -> Result<Vec<SocketAddr>, CredentialsError> {
    let addrs = tokio::net::lookup_host((target.host.as_str(), target.port))
        .await
        .map_err(|_| CredentialsError::Failed("relay dns failed".into()))?;
    let mut resolved = Vec::new();
    for addr in addrs {
        if addr.ip().is_unspecified() || resolved.contains(&addr) {
            continue;
        }
        resolved.push(addr);
    }
    if resolved.is_empty() {
        return Err(CredentialsError::Failed("relay dns failed".into()));
    }
    Ok(resolved)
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
