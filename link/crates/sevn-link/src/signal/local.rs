//! Local (WS-session) signalling: host candidates only, no STUN/TURN (plan 0065 D4, D5).

use std::net::SocketAddr;
use std::time::Instant;

use str0m::Candidate;
use str0m::Rtc;
use str0m::change::SdpOffer;
use str0m::channel::{ChannelConfig, Reliability};

use super::{CreatedChannel, SignalError};

use crate::channels::CHANNEL_SPECS;

pub fn accept_offer(rtc: &mut Rtc, sdp: &str) -> Result<String, SignalError> {
    let offer =
        SdpOffer::from_sdp_string(sdp).map_err(|err| SignalError::Failed(err.to_string()))?;
    let answer = rtc
        .sdp_api()
        .accept_offer(offer)
        .map_err(|err| SignalError::Failed(err.to_string()))?;
    Ok(answer.to_sdp_string())
}

/// Create the three D6 ordered, reliable negotiated channels (ids 0, 1, 2).
pub fn create_fixed_channels(rtc: &mut Rtc) -> Vec<CreatedChannel> {
    let mut channels = Vec::with_capacity(CHANNEL_SPECS.len());
    for (id, label) in CHANNEL_SPECS {
        let channel_id = rtc
            .direct_api()
            .create_data_channel(channel_config(id, label));
        channels.push(CreatedChannel {
            our_id: Some(id),
            label: label.to_owned(),
            id: channel_id,
        });
    }
    channels
}

pub fn add_candidate(rtc: &mut Rtc, candidate: &str) -> Result<(), SignalError> {
    let line = candidate.trim();
    let line = line.strip_prefix("a=").unwrap_or(line).trim();
    if line.is_empty() {
        return Ok(());
    }
    match Candidate::from_sdp_string(line) {
        Ok(candidate) => {
            rtc.add_remote_candidate(candidate);
            Ok(())
        }
        Err(err) => Err(SignalError::Failed(format!("candidate: {err}"))),
    }
}

pub fn channel_config(id: u16, label: &str) -> ChannelConfig {
    ChannelConfig {
        label: label.to_owned(),
        ordered: true,
        reliability: Reliability::Reliable,
        negotiated: Some(id),
        protocol: String::new(),
    }
}

/// D5: local mode gathers host candidates only (loopback plus interface IPv4s).
pub fn host_candidates(rtc: &mut Rtc, addresses: &[SocketAddr]) -> Vec<String> {
    let mut out = Vec::new();
    for address in addresses {
        if let Ok(candidate) = Candidate::host(*address, "udp")
            && let Some(added) = rtc.add_local_candidate(candidate)
        {
            let sdp = added.to_sdp_string();
            if !out.contains(&sdp) {
                out.push(sdp);
            }
        }
    }
    out
}

pub(crate) fn local_ipv4s() -> Vec<std::net::Ipv4Addr> {
    let mut ips = vec![std::net::Ipv4Addr::LOCALHOST];
    // SAFETY: getifaddrs writes a linked list we walk and free with freeifaddrs.
    unsafe {
        let mut head: *mut libc::ifaddrs = std::ptr::null_mut();
        if libc::getifaddrs(&mut head) != 0 || head.is_null() {
            return ips;
        }
        let mut cursor = head;
        while !cursor.is_null() {
            let item = &*cursor;
            if !item.ifa_addr.is_null() && (*item.ifa_addr).sa_family as i32 == libc::AF_INET {
                let addr = &*(item.ifa_addr as *const libc::sockaddr_in);
                let ip = std::net::Ipv4Addr::from(u32::from_be(addr.sin_addr.s_addr));
                if !ip.is_unspecified() && !ips.contains(&ip) {
                    ips.push(ip);
                }
            }
            cursor = item.ifa_next;
        }
        libc::freeifaddrs(head);
    }
    ips
}

pub fn now() -> Instant {
    Instant::now()
}
