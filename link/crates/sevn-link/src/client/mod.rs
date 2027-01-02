//! Client mode for sevn-link (plan 0068 D2–D7).
//!
//! [`LinkClient`] is an offerer WebRTC peer that opens the `rpc`, `events`
//! and `files` DataChannels, receives an optional H.264 video track, and
//! reports everything through callback interfaces that [`sevn-link-ffi`]
//! exports to Swift.

use std::sync::{Arc, Mutex, MutexGuard, mpsc as std_mpsc};
use std::thread::JoinHandle;

use tokio::sync::mpsc;

pub mod edge;
pub mod peer;
pub mod video_rx;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RelayConfig {
    pub host_id: String,
    pub device_id: String,
    pub credentials: crate::turn::TurnCredentials,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct LinkConfig {
    pub client_name: String,
    pub relay: Option<RelayConfig>,
    pub connect_timeout: Option<std::time::Duration>,
}

impl Default for LinkConfig {
    fn default() -> Self {
        Self {
            client_name: "sevn".to_owned(),
            relay: None,
            connect_timeout: None,
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Hash)]
pub struct StreamHandle {
    pub id: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Hash)]
pub enum Channel {
    Rpc,
    Events,
    Files,
    Stream(StreamHandle),
}

impl Channel {
    pub fn label(&self) -> String {
        match self {
            Self::Rpc => "rpc".to_owned(),
            Self::Events => "events".to_owned(),
            Self::Files => "files".to_owned(),
            Self::Stream(handle) => format!("stream:{}", handle.id),
        }
    }

    pub fn from_label(label: &str) -> Option<Self> {
        match label {
            "rpc" => Some(Self::Rpc),
            "events" => Some(Self::Events),
            "files" => Some(Self::Files),
            other => other
                .strip_prefix("stream:")
                .map(|id| Self::Stream(StreamHandle { id: id.to_owned() })),
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum LinkState {
    Connecting,
    Connected,
    Closed,
}

#[derive(Debug, Clone, PartialEq, Eq, thiserror::Error)]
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

pub trait Signaling: Send + Sync {
    fn send_offer(&self, sdp: String);
    fn send_candidate(&self, candidate: String);
}

pub trait HandshakeSigner: Send + Sync {
    fn sign(&self, payload: Vec<u8>) -> Vec<u8>;
    fn verify_host(&self, payload: Vec<u8>, sig: Vec<u8>) -> bool;
}

pub trait LinkListener: Send + Sync {
    fn on_open(&self, channel: Channel);
    fn on_text(&self, channel: Channel, text: String);
    fn on_binary(&self, channel: Channel, bytes: Vec<u8>);
    fn on_close(&self, code: u16, reason: String);
    fn on_state(&self, state: LinkState);
}

pub trait VideoListener: Send + Sync {
    fn on_frame(&self, nal_units: Vec<u8>, timestamp_us: u64, keyframe: bool);
}

type Reply = std_mpsc::Sender<Result<(), LinkError>>;

pub(crate) enum ClientCommand {
    Connect {
        signaling: Arc<dyn Signaling>,
        signer: Arc<dyn HandshakeSigner>,
        reply: Reply,
    },
    Answer {
        sdp: String,
        candidates: Vec<String>,
    },
    Candidate {
        candidate: String,
    },
    SendText {
        channel: Channel,
        text: String,
    },
    SendBinary {
        channel: Channel,
        bytes: Vec<u8>,
    },
    OpenStream {
        handle: StreamHandle,
    },
    Close,
}

pub(crate) struct Shared {
    listener: Mutex<Option<Arc<dyn LinkListener>>>,
    video: Mutex<Option<Arc<dyn VideoListener>>>,
    cmd_tx: mpsc::UnboundedSender<ClientCommand>,
}

fn lock_or_recover<T>(mutex: &Mutex<T>) -> MutexGuard<'_, T> {
    mutex.lock().unwrap_or_else(|err| err.into_inner())
}

impl Shared {
    pub(crate) fn listener(&self) -> Option<Arc<dyn LinkListener>> {
        lock_or_recover(&self.listener).clone()
    }

    pub(crate) fn video(&self) -> Option<Arc<dyn VideoListener>> {
        lock_or_recover(&self.video).clone()
    }
}

pub struct LinkClient {
    shared: Arc<Shared>,
    worker: Mutex<Option<JoinHandle<()>>>,
}

impl LinkClient {
    pub fn new(config: LinkConfig) -> Self {
        let (cmd_tx, cmd_rx) = mpsc::unbounded_channel();
        let shared = Arc::new(Shared {
            listener: Mutex::new(None),
            video: Mutex::new(None),
            cmd_tx,
        });
        let worker_shared = Arc::clone(&shared);
        let worker = std::thread::Builder::new()
            .name("sevn-link-client".to_owned())
            .spawn(move || peer::run_worker(config, cmd_rx, worker_shared))
            .expect("spawn sevn-link client worker");
        Self {
            shared,
            worker: Mutex::new(Some(worker)),
        }
    }

    pub fn connect(
        &self,
        signaling: Arc<dyn Signaling>,
        signer: Arc<dyn HandshakeSigner>,
    ) -> Result<(), LinkError> {
        let (reply_tx, reply_rx) = std_mpsc::channel();
        self.shared
            .cmd_tx
            .send(ClientCommand::Connect {
                signaling,
                signer,
                reply: reply_tx,
            })
            .map_err(|_| LinkError::Stopped)?;
        reply_rx.recv().map_err(|_| LinkError::Stopped)?
    }

    pub fn on_answer(&self, sdp: String, candidates: Vec<String>) {
        let _ = self
            .shared
            .cmd_tx
            .send(ClientCommand::Answer { sdp, candidates });
    }

    pub fn on_candidate(&self, candidate: String) {
        let _ = self
            .shared
            .cmd_tx
            .send(ClientCommand::Candidate { candidate });
    }

    pub fn send_text(&self, channel: Channel, text: String) {
        let _ = self
            .shared
            .cmd_tx
            .send(ClientCommand::SendText { channel, text });
    }

    pub fn send_binary(&self, channel: Channel, bytes: Vec<u8>) {
        let _ = self
            .shared
            .cmd_tx
            .send(ClientCommand::SendBinary { channel, bytes });
    }

    pub fn set_listener(&self, listener: Arc<dyn LinkListener>) {
        *lock_or_recover(&self.shared.listener) = Some(listener);
    }

    pub fn open_stream(&self, id: String) -> StreamHandle {
        let handle = StreamHandle { id };
        let _ = self.shared.cmd_tx.send(ClientCommand::OpenStream {
            handle: handle.clone(),
        });
        handle
    }

    pub fn start_video(&self, listener: Arc<dyn VideoListener>) {
        *lock_or_recover(&self.shared.video) = Some(listener);
    }

    pub fn close(&self) {
        let _ = self.shared.cmd_tx.send(ClientCommand::Close);
    }
}

impl Drop for LinkClient {
    fn drop(&mut self) {
        let _ = self.shared.cmd_tx.send(ClientCommand::Close);
        if let Some(worker) = lock_or_recover(&self.worker).take() {
            let _ = worker.join();
        }
    }
}
