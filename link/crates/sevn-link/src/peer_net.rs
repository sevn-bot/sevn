//! Shared host/client peer networking: local host sockets or a TURN relay.

use std::net::SocketAddr;
use std::sync::Arc;

use str0m::Candidate;
use str0m::net::{Protocol, Receive};
use str0m::{Input, Rtc};
use tokio::net::UdpSocket;
use tokio::sync::mpsc;
use tracing::warn;

use crate::signal;
use crate::turn::{self, TurnCredentials, TurnSide};

pub(crate) struct TaskGuard(pub(crate) Vec<tokio::task::JoinHandle<()>>);

impl Drop for TaskGuard {
    fn drop(&mut self) {
        for task in &self.0 {
            task.abort();
        }
    }
}

/// Bound how many queued packets one select wakeup may drain so a packet
/// flood cannot starve commands or timers.
const PACKET_BATCH: usize = 64;

pub(crate) struct LocalNet {
    sockets: Vec<(SocketAddr, Arc<UdpSocket>)>,
    packet_rx: mpsc::UnboundedReceiver<(SocketAddr, Vec<u8>, SocketAddr)>,
    _readers: TaskGuard,
}

pub(crate) struct RelayNet {
    side: TurnSide,
    sock: Arc<UdpSocket>,
    net_rx: mpsc::UnboundedReceiver<Vec<u8>>,
    stream: bool,
    relayed: SocketAddr,
}

pub(crate) enum PeerNet {
    Local(LocalNet),
    Relay(Box<RelayNet>),
}

pub(crate) enum NetInput {
    Local {
        destination: SocketAddr,
        data: Vec<u8>,
        source: SocketAddr,
    },
    Relay(Vec<u8>),
    Closed,
}

/// Bind local host sockets and add host candidates to `rtc`.
pub(crate) fn local_net(rtc: &mut Rtc) -> Result<(PeerNet, Vec<String>), String> {
    let sockets = signal::local::bind_udp_sockets()?;
    let local_addrs: Vec<SocketAddr> = sockets.iter().map(|(addr, _)| *addr).collect();
    let candidates = signal::local::host_candidates(rtc, &local_addrs);
    let (packet_tx, packet_rx) = mpsc::unbounded_channel::<(SocketAddr, Vec<u8>, SocketAddr)>();
    let readers = signal::local::spawn_packet_readers(&sockets, packet_tx);
    Ok((
        PeerNet::Local(LocalNet {
            sockets,
            packet_rx,
            _readers: TaskGuard(readers),
        }),
        candidates,
    ))
}

/// Allocate one relay and add only its relay candidate to `rtc`.
pub(crate) async fn relay_net(
    rtc: &mut Rtc,
    credentials: &TurnCredentials,
) -> Result<(PeerNet, Vec<String>), String> {
    relay_net_with_timeout(rtc, credentials, turn::ALLOCATION_TIMEOUT).await
}

/// Allocate one relay within `timeout` and add only its relay candidate to `rtc`.
pub(crate) async fn relay_net_with_timeout(
    rtc: &mut Rtc,
    credentials: &TurnCredentials,
    timeout: std::time::Duration,
) -> Result<(PeerNet, Vec<String>), String> {
    let bringup = turn::allocate_with_timeout(credentials, None, timeout)
        .await
        .map_err(|err| err.to_string())?;
    let relayed = bringup.side.relayed();
    let local = bringup.side.local();
    let candidate = Candidate::relayed(relayed, local, "udp")
        .map_err(|err| format!("relay candidate: {err}"))?;
    let Some(added) = rtc.add_local_candidate(candidate) else {
        return Err("relay candidate rejected".into());
    };
    let candidates = vec![added.to_sdp_string()];
    Ok((
        PeerNet::Relay(Box::new(RelayNet {
            side: bringup.side,
            sock: bringup.sock,
            net_rx: bringup.net_rx,
            stream: bringup.stream,
            relayed,
        })),
        candidates,
    ))
}

pub(crate) async fn flush_relay(net: &mut PeerNet) -> Result<(), String> {
    if let PeerNet::Relay(relay) = net {
        relay.side.flush().await.map_err(|err| err.to_string())?;
    }
    Ok(())
}

pub(crate) async fn next_input(net: &mut PeerNet) -> NetInput {
    match net {
        PeerNet::Local(local) => match local.packet_rx.recv().await {
            Some((destination, data, source)) => NetInput::Local {
                destination,
                data,
                source,
            },
            None => NetInput::Closed,
        },
        PeerNet::Relay(relay) => {
            if relay.stream {
                match relay.net_rx.recv().await {
                    Some(frame) => NetInput::Relay(frame),
                    None => NetInput::Closed,
                }
            } else {
                let mut buf = vec![0_u8; 16 * 1024];
                match relay.sock.recv(&mut buf).await {
                    Ok(size) => {
                        buf.truncate(size);
                        NetInput::Relay(buf)
                    }
                    Err(_) => NetInput::Closed,
                }
            }
        }
    }
}

pub(crate) async fn handle_net_input(
    net: &mut PeerNet,
    rtc: &mut Rtc,
    input: NetInput,
) -> Result<bool, String> {
    match input {
        NetInput::Local {
            destination,
            data,
            source,
        } => {
            feed_local(rtc, destination, data, source);
            if let PeerNet::Local(local) = net {
                for _ in 1..PACKET_BATCH {
                    let Ok((destination, data, source)) = local.packet_rx.try_recv() else {
                        break;
                    };
                    feed_local(rtc, destination, data, source);
                }
            }
            Ok(false)
        }
        NetInput::Relay(frame) => {
            take_relay(net, rtc, &frame).await?;
            for _ in 1..PACKET_BATCH {
                let next = match net {
                    PeerNet::Relay(relay) if relay.stream => relay.net_rx.try_recv().ok(),
                    PeerNet::Relay(relay) => {
                        let mut buf = vec![0_u8; 16 * 1024];
                        match relay.sock.try_recv(&mut buf) {
                            Ok(size) => {
                                buf.truncate(size);
                                Some(buf)
                            }
                            Err(_) => None,
                        }
                    }
                    PeerNet::Local(_) => None,
                };
                let Some(frame) = next else {
                    break;
                };
                take_relay(net, rtc, &frame).await?;
            }
            Ok(false)
        }
        NetInput::Closed => Ok(true),
    }
}

fn feed_local(rtc: &mut Rtc, destination: SocketAddr, data: Vec<u8>, source: SocketAddr) {
    if let Ok(message) = Receive::new(Protocol::Udp, source, destination, &data) {
        let _ = rtc.handle_input(Input::Receive(std::time::Instant::now(), message));
    }
}

pub(crate) async fn send_transmit(
    net: &mut PeerNet,
    source: SocketAddr,
    destination: SocketAddr,
    contents: &[u8],
) -> Result<(), String> {
    match net {
        PeerNet::Local(local) => {
            signal::local::send_transmit(&local.sockets, source, destination, contents).await;
            Ok(())
        }
        PeerNet::Relay(relay) => {
            relay
                .side
                .send_payload(destination, contents)
                .map_err(|err| err.to_string())?;
            relay.side.flush().await.map_err(|err| err.to_string())?;
            Ok(())
        }
    }
}

async fn take_relay(net: &mut PeerNet, rtc: &mut Rtc, datagram: &[u8]) -> Result<(), String> {
    let PeerNet::Relay(relay) = net else {
        return Ok(());
    };
    let relayed = relay.relayed;
    let inbound = relay.side.ingest(datagram).map_err(|err| err.to_string())?;
    for (source, bytes) in inbound {
        if let Ok(message) = Receive::new(Protocol::Udp, source, relayed, &bytes) {
            let _ = rtc.handle_input(Input::Receive(std::time::Instant::now(), message));
        }
    }
    Ok(())
}

pub(crate) async fn add_remote_candidate(
    net: &mut PeerNet,
    rtc: &mut Rtc,
    candidate_sdp: &str,
) -> Result<(), String> {
    let line = candidate_sdp.trim();
    let line = line.strip_prefix("a=").unwrap_or(line).trim();
    if line.is_empty() {
        return Ok(());
    }
    let PeerNet::Relay(relay) = net else {
        if let Err(err) = signal::local::add_candidate(rtc, line) {
            warn!(error = %err, "ignoring malformed candidate");
        }
        return Ok(());
    };
    if !line.contains(" typ relay") {
        return Ok(());
    }
    let Ok(candidate) = Candidate::from_sdp_string(line) else {
        warn!("ignoring malformed relay candidate");
        return Ok(());
    };
    relay
        .side
        .permit(candidate.addr())
        .map_err(|err| err.to_string())?;
    relay.side.flush().await.map_err(|err| err.to_string())?;
    rtc.add_remote_candidate(candidate);
    Ok(())
}
