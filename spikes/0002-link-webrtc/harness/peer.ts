const FILE_BYTES = 10 * 1024 * 1024;
const HEADER = 24;

const params = new URLSearchParams(location.search);
const scenario = params.get("scenario") ?? "";
const signalUrl = params.get("signal") ?? "";

const spike = {
  channels: [],
  receivedBytes: 0,
  receivedSha256: "",
};
window.sevnSpike = spike;

const specs = [
  { id: 0, label: "rpc" },
  { id: 1, label: "events" },
  { id: 2, label: "files" },
];

const started = performance.now();
const logEl = document.querySelector("#log");
function log(line) {
  if (logEl) {
    logEl.textContent += `${line}\n`;
  }
  // Mirror to the serving spike-peer so a phone run is read on the Mac.
  fetch(`/log?line=${encodeURIComponent(safe(line))}`).catch(() => undefined);
}
function safe(err) {
  const text = String(err && err.message ? err.message : err);
  if (/\b\d{1,3}(\.\d{1,3}){3}\b/.test(text) || /turns?:/i.test(text) || /credential/i.test(text)) {
    return "failed";
  }
  return text.slice(0, 160);
}

log("page loaded");
log(`agent ${navigator.userAgent}`);
const relay = params.get("relay") === "1";
const iceServers = relay ? await relayServers() : [];
const pc = new RTCPeerConnection(
  relay ? { iceServers, iceTransportPolicy: "relay" } : { iceServers: [] },
);
pc.onconnectionstatechange = () => {
  log(`connection ${pc.connectionState}`);
  if (pc.connectionState === "connected") {
    void logPath();
  }
};
pc.oniceconnectionstatechange = () => log(`ice ${pc.iceConnectionState}`);
pc.onicegatheringstatechange = () => log(`gathering ${pc.iceGatheringState}`);

// Candidate types of the selected pair: proves relay on the cellular run.
async function logPath() {
  const stats = await pc.getStats();
  for (const report of stats.values()) {
    if (report.type !== "candidate-pair" || report.state !== "succeeded" || !report.nominated) {
      continue;
    }
    const local = stats.get(report.localCandidateId);
    const remote = stats.get(report.remoteCandidateId);
    log(`path local ${local?.candidateType ?? "unknown"} remote ${remote?.candidateType ?? "unknown"}`);
    return;
  }
  log("path unknown");
}

async function relayServers() {
  const response = await fetch("/ice.json");
  if (!response.ok) {
    log("relay configuration unavailable");
    return [];
  }
  const body = await response.json();
  return Array.isArray(body.iceServers) ? body.iceServers : [];
}
pc.ontrack = (event) => {
  const video = document.querySelector("video");
  if (!video) {
    return;
  }
  video.srcObject = event.streams[0] ?? new MediaStream([event.track]);
  const play = video.play();
  if (play) {
    play.catch(() => undefined);
  }
  if (!("requestVideoFrameCallback" in video)) {
    return;
  }
  video.requestVideoFrameCallback((_now, metadata) => {
    log(`first frame ${Math.round(performance.now() - started)} ms ${metadata.width}x${metadata.height}`);
  });
};
const dataChannels = specs.map((spec) => {
  const channel = pc.createDataChannel(spec.label, {
    ordered: true,
    negotiated: true,
    id: spec.id,
  });
  channel.binaryType = "arraybuffer";
  return channel;
});

const parts = new Map();
let got = 0;

dataChannels[2].onmessage = (event) => {
  const bytes = new Uint8Array(event.data);
  if (bytes.length < HEADER) {
    return;
  }
  const offset = Number(new DataView(bytes.buffer, bytes.byteOffset + 16, 8).getBigUint64(0));
  const payload = bytes.subarray(HEADER);
  if (!parts.has(offset)) {
    parts.set(offset, payload);
    got += payload.length;
  }
  if (got >= FILE_BYTES) {
    void finishFile();
  }
};

async function finishFile() {
  const out = new Uint8Array(FILE_BYTES);
  let cursor = 0;
  const offsets = [...parts.keys()].sort((a, b) => a - b);
  for (const offset of offsets) {
    const payload = parts.get(offset);
    out.set(payload, cursor);
    cursor += payload.length;
  }
  const digest = await crypto.subtle.digest("SHA-256", out);
  const hex = [...new Uint8Array(digest)].map((byte) => byte.toString(16).padStart(2, "0")).join("");
  spike.receivedSha256 = hex;
  spike.receivedBytes = out.length;
}

let openCount = 0;
for (const channel of dataChannels) {
  channel.onopen = () => {
    openCount += 1;
    if (openCount !== specs.length) {
      return;
    }
    spike.channels = specs.map((spec) => ({ id: spec.id, label: spec.label }));
    log(`channels open ${Math.round(performance.now() - started)} ms`);
    if (scenario === "file") {
      dataChannels[0].send(new TextEncoder().encode("ready"));
    }
  };
}

const pending = [];
let haveRemote = false;

function send(message) {
  if (ws.readyState === WebSocket.OPEN) {
    ws.send(JSON.stringify(message));
  }
}

async function flush() {
  const queued = pending.splice(0);
  for (const candidate of queued) {
    await pc.addIceCandidate(candidate);
  }
}

const ws = new WebSocket(signalUrl);
ws.onopen = () => log("signal open");
ws.onerror = () => log("signal failed");
ws.onclose = () => log("signal closed");
ws.onmessage = async (event) => {
  let message;
  try {
    message = JSON.parse(event.data);
  } catch (err) {
    log(`signal ${safe(err)}`);
    return;
  }
  try {
    await onSignal(message);
  } catch (err) {
    log(`signal ${safe(err)}`);
  }
};

async function onSignal(message) {
  if (message.kind === "role" && message.role === "offerer") {
    const offer = await pc.createOffer();
    await pc.setLocalDescription(offer);
    send({ kind: "offer", sdp: pc.localDescription.sdp });
  } else if (message.kind === "offer") {
    await pc.setRemoteDescription({ type: "offer", sdp: message.sdp });
    haveRemote = true;
    const answer = await pc.createAnswer();
    await pc.setLocalDescription(answer);
    send({ kind: "answer", sdp: pc.localDescription.sdp });
    await flush();
  } else if (message.kind === "answer") {
    await pc.setRemoteDescription({ type: "answer", sdp: message.sdp });
    haveRemote = true;
    await flush();
  } else if (message.kind === "candidate" && message.candidate) {
    const candidate = {
      candidate: message.candidate,
      sdpMid: message.sdpMid ?? "0",
      sdpMLineIndex: message.sdpMLineIndex ?? 0,
    };
    if (haveRemote) {
      await pc.addIceCandidate(candidate);
    } else {
      pending.push(candidate);
    }
  }
};

pc.onicecandidate = (event) => {
  if (!event.candidate) {
    return;
  }
  log(`local candidate ${event.candidate.type ?? "unknown"}`);
  send({
    kind: "candidate",
    candidate: event.candidate.candidate,
    sdpMid: event.candidate.sdpMid,
    sdpMLineIndex: event.candidate.sdpMLineIndex,
  });
};
