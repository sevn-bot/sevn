//! UniFFI bindings for the sevn-link Apple client (plan 0068 D2, D3, D6).
//!
//! The exported surface is exactly the callback interfaces and `LinkClient`
//! methods in D2; the Rust implementation lives in `sevn-link`'s client mode.

use std::sync::Arc;

use sevn_link::client as core;

uniffi::setup_scaffolding!();

#[derive(Clone, PartialEq, Eq, uniffi::Record)]
pub struct LinkRelayCredentials {
    pub host_id: String,
    pub device_id: String,
    pub urls: Vec<String>,
    pub username: String,
    pub credential: String,
    pub ttl: u64,
}

impl std::fmt::Debug for LinkRelayCredentials {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("LinkRelayCredentials")
            .field("host_id", &self.host_id)
            .field("device_id", &self.device_id)
            .field("urls", &self.urls)
            .field("username", &"<redacted>")
            .field("credential", &"<redacted>")
            .field("ttl", &self.ttl)
            .finish()
    }
}

impl From<LinkRelayCredentials> for core::RelayConfig {
    fn from(value: LinkRelayCredentials) -> Self {
        Self {
            host_id: value.host_id,
            device_id: value.device_id,
            credentials: sevn_link::turn::TurnCredentials {
                urls: value.urls,
                username: value.username,
                credential: value.credential,
                ttl: value.ttl,
            },
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq, uniffi::Record)]
pub struct LinkConfig {
    pub client_name: String,
    #[uniffi(default)]
    pub relay: Option<LinkRelayCredentials>,
    #[uniffi(default)]
    pub connect_timeout_ms: Option<u64>,
}

impl From<LinkConfig> for core::LinkConfig {
    fn from(config: LinkConfig) -> Self {
        Self {
            client_name: config.client_name,
            relay: config.relay.map(Into::into),
            connect_timeout: config
                .connect_timeout_ms
                .map(std::time::Duration::from_millis),
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq, uniffi::Record)]
pub struct StreamHandle {
    pub id: String,
}

impl From<core::StreamHandle> for StreamHandle {
    fn from(handle: core::StreamHandle) -> Self {
        Self { id: handle.id }
    }
}

impl From<StreamHandle> for core::StreamHandle {
    fn from(handle: StreamHandle) -> Self {
        Self { id: handle.id }
    }
}

#[derive(Debug, Clone, PartialEq, Eq, uniffi::Enum)]
pub enum Channel {
    Rpc,
    Events,
    Files,
    Stream { stream: StreamHandle },
}

impl From<core::Channel> for Channel {
    fn from(channel: core::Channel) -> Self {
        match channel {
            core::Channel::Rpc => Self::Rpc,
            core::Channel::Events => Self::Events,
            core::Channel::Files => Self::Files,
            core::Channel::Stream(stream) => Self::Stream {
                stream: stream.into(),
            },
        }
    }
}

impl From<Channel> for core::Channel {
    fn from(channel: Channel) -> Self {
        match channel {
            Channel::Rpc => Self::Rpc,
            Channel::Events => Self::Events,
            Channel::Files => Self::Files,
            Channel::Stream { stream } => Self::Stream(stream.into()),
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, uniffi::Enum)]
pub enum LinkState {
    Connecting,
    Connected,
    Closed,
}

impl From<core::LinkState> for LinkState {
    fn from(state: core::LinkState) -> Self {
        match state {
            core::LinkState::Connecting => Self::Connecting,
            core::LinkState::Connected => Self::Connected,
            core::LinkState::Closed => Self::Closed,
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq, thiserror::Error, uniffi::Error)]
pub enum LinkError {
    #[error("invalid config: {0}")]
    InvalidConfig(String),
    #[error("client is already connecting or connected")]
    AlreadyConnected,
    #[error("connection failed: {0}")]
    ConnectFailed(String),
    #[error("client stopped")]
    Stopped,
}

impl From<core::LinkError> for LinkError {
    fn from(error: core::LinkError) -> Self {
        match error {
            core::LinkError::InvalidConfig(message) => Self::InvalidConfig(message),
            core::LinkError::AlreadyConnected => Self::AlreadyConnected,
            core::LinkError::ConnectFailed(message) => Self::ConnectFailed(message),
            core::LinkError::Stopped => Self::Stopped,
        }
    }
}

#[uniffi::export(callback_interface)]
pub trait Signaling: Send + Sync {
    fn send_offer(&self, sdp: String);
    fn send_candidate(&self, candidate: String);
}

#[uniffi::export(callback_interface)]
pub trait HandshakeSigner: Send + Sync {
    fn sign(&self, payload: Vec<u8>) -> Vec<u8>;
    fn verify_host(&self, payload: Vec<u8>, sig: Vec<u8>) -> bool;
}

#[uniffi::export(callback_interface)]
pub trait LinkListener: Send + Sync {
    fn on_open(&self, channel: Channel);
    fn on_text(&self, channel: Channel, text: String);
    fn on_binary(&self, channel: Channel, bytes: Vec<u8>);
    fn on_close(&self, code: u16, reason: String);
    fn on_state(&self, state: LinkState);
}

#[uniffi::export(callback_interface)]
pub trait VideoListener: Send + Sync {
    fn on_frame(&self, nal_units: Vec<u8>, timestamp_us: u64, keyframe: bool);
}

struct SignalingAdapter(Box<dyn Signaling>);

impl core::Signaling for SignalingAdapter {
    fn send_offer(&self, sdp: String) {
        self.0.send_offer(sdp);
    }

    fn send_candidate(&self, candidate: String) {
        self.0.send_candidate(candidate);
    }
}

struct SignerAdapter(Box<dyn HandshakeSigner>);

impl core::HandshakeSigner for SignerAdapter {
    fn sign(&self, payload: Vec<u8>) -> Vec<u8> {
        self.0.sign(payload)
    }

    fn verify_host(&self, payload: Vec<u8>, sig: Vec<u8>) -> bool {
        self.0.verify_host(payload, sig)
    }
}

struct ListenerAdapter(Box<dyn LinkListener>);

impl core::LinkListener for ListenerAdapter {
    fn on_open(&self, channel: core::Channel) {
        self.0.on_open(channel.into());
    }

    fn on_text(&self, channel: core::Channel, text: String) {
        self.0.on_text(channel.into(), text);
    }

    fn on_binary(&self, channel: core::Channel, bytes: Vec<u8>) {
        self.0.on_binary(channel.into(), bytes);
    }

    fn on_close(&self, code: u16, reason: String) {
        self.0.on_close(code, reason);
    }

    fn on_state(&self, state: core::LinkState) {
        self.0.on_state(state.into());
    }
}

struct VideoAdapter(Box<dyn VideoListener>);

impl core::VideoListener for VideoAdapter {
    fn on_frame(&self, nal_units: Vec<u8>, timestamp_us: u64, keyframe: bool) {
        self.0.on_frame(nal_units, timestamp_us, keyframe);
    }
}

#[derive(uniffi::Object)]
pub struct LinkClient {
    inner: core::LinkClient,
}

#[uniffi::export]
impl LinkClient {
    #[uniffi::constructor]
    pub fn new(config: LinkConfig) -> Self {
        Self {
            inner: core::LinkClient::new(config.into()),
        }
    }

    pub fn connect(
        &self,
        signaling: Box<dyn Signaling>,
        signer: Box<dyn HandshakeSigner>,
    ) -> Result<(), LinkError> {
        self.inner
            .connect(
                Arc::new(SignalingAdapter(signaling)),
                Arc::new(SignerAdapter(signer)),
            )
            .map_err(LinkError::from)
    }

    pub fn on_answer(&self, sdp: String, candidates: Vec<String>) {
        self.inner.on_answer(sdp, candidates);
    }

    pub fn on_candidate(&self, candidate: String) {
        self.inner.on_candidate(candidate);
    }

    pub fn send_text(&self, channel: Channel, text: String) {
        self.inner.send_text(channel.into(), text);
    }

    pub fn send_binary(&self, channel: Channel, bytes: Vec<u8>) {
        self.inner.send_binary(channel.into(), bytes);
    }

    pub fn set_listener(&self, listener: Box<dyn LinkListener>) {
        self.inner.set_listener(Arc::new(ListenerAdapter(listener)));
    }

    pub fn open_stream(&self, id: String) -> StreamHandle {
        self.inner.open_stream(id).into()
    }

    pub fn start_video(&self, listener: Box<dyn VideoListener>) {
        self.inner.start_video(Arc::new(VideoAdapter(listener)));
    }

    pub fn close(&self) {
        self.inner.close();
    }
}
