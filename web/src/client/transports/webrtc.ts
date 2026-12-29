/** Local WebRTC transport upgrade through sevn-link (plan 0065 D7). */
import { KeyringLocked, KeyringUnavailable } from "../errors.ts";
import {
  answerDtlsChallenge,
  HandshakeRejected,
  readDtlsFingerprints,
} from "../handshake.ts";
import { type DeviceKey, fingerprint, toBase64Url } from "../keys.ts";
import { platform } from "../platform.ts";

export type LinkMethod = "link.offer" | "link.candidate" | "link.close";

export type LinkCall = (
  method: LinkMethod,
  params: Record<string, unknown>,
) => Promise<Record<string, unknown>>;

export type LinkUpgradeOptions = {
  call: LinkCall;
  onRpcText: (text: string) => void;
  onEventsText: (text: string) => void;
  onFilesBinary?: (data: ArrayBuffer) => void;
  onVideoTrack?: (stream: MediaStream) => void;
  /** Add the recvonly screen-video transceiver (only when a screen is being viewed). */
  withVideo?: boolean;
  onOpen: () => void;
  onFallback: (reason: string) => void;
  iceTimeoutMs?: number;
  PeerConnection?: typeof RTCPeerConnection;
};

type PendingCandidate = {
  candidate: string;
  sdpMid: string | null;
  sdpMLineIndex: number | null;
};

const DEFAULT_ICE_TIMEOUT_MS = 5000;
const LABELS = ["rpc", "events", "files"] as const;
const IDS = [0, 1, 2] as const;

function messageText(data: unknown): string {
  if (typeof data === "string") {
    return data;
  }
  if (data instanceof ArrayBuffer) {
    return new TextDecoder().decode(data);
  }
  if (ArrayBuffer.isView(data)) {
    return new TextDecoder().decode(
      new Uint8Array(data.buffer, data.byteOffset, data.byteLength),
    );
  }
  return String(data);
}

function attachVideoReceiver(
  pc: RTCPeerConnection,
  withVideo: boolean | undefined,
  onVideoTrack: ((stream: MediaStream) => void) | undefined,
): void {
  const transceiverPc = pc as RTCPeerConnection & {
    addTransceiver?: (
      kind: string,
      init?: {
        direction?: "recvonly" | "sendonly" | "sendrecv" | "inactive";
      },
    ) => unknown;
  };
  if (
    withVideo === true &&
    typeof transceiverPc.addTransceiver === "function"
  ) {
    transceiverPc.addTransceiver("video", { direction: "recvonly" });
  }
  pc.ontrack = (event: RTCTrackEvent) => {
    if (event.track.kind !== "video" || onVideoTrack === undefined) {
      return;
    }
    const stream = event.streams[0] ?? new MediaStream([event.track]);
    onVideoTrack(stream);
  };
}

export class WebRtcTransport {
  private readonly options: LinkUpgradeOptions;
  private readonly pc: RTCPeerConnection;
  private readonly channels: Map<string, RTCDataChannel>;
  private readonly dynamicChannels = new Set<RTCDataChannel>();
  private readonly openChannels = new Set<string>();
  private readonly pending: PendingCandidate[] = [];
  private timer: ReturnType<typeof setTimeout> | undefined;
  private opened = false;
  private closed = false;
  private offerSent = false;

  constructor(options: LinkUpgradeOptions) {
    this.options = options;
    const PeerConnection =
      options.PeerConnection ?? globalThis.RTCPeerConnection;
    this.pc = new PeerConnection({ iceServers: [] });
    this.pc.ondatachannel = (event: RTCDataChannelEvent) => {
      this.acceptDynamicChannel(event.channel);
    };
    attachVideoReceiver(this.pc, options.withVideo, options.onVideoTrack);
    this.channels = new Map();
    for (let index = 0; index < LABELS.length; index += 1) {
      const label = LABELS[index];
      const id = IDS[index];
      const channel = this.pc.createDataChannel(label, {
        ordered: true,
        negotiated: true,
        id,
      });
      channel.binaryType = "arraybuffer";
      channel.onopen = () => {
        this.onChannelOpen(label);
      };
      channel.onmessage = (event: MessageEvent) => {
        if (label === "rpc") {
          this.options.onRpcText(messageText(event.data));
        } else if (label === "events") {
          this.options.onEventsText(messageText(event.data));
        } else {
          this.onFilesMessage(event.data);
        }
      };
      channel.onclose = () => {
        if (this.closed) {
          return;
        }
        if (this.opened) {
          this.lose("channel_closed");
        } else {
          this.fallback("channel_closed");
        }
      };
      this.channels.set(label, channel);
    }
    this.pc.onicecandidate = (event: RTCPeerConnectionIceEvent) => {
      if (event.candidate === null) {
        return;
      }
      const candidate: PendingCandidate = {
        candidate: event.candidate.candidate,
        sdpMid: event.candidate.sdpMid ?? null,
        sdpMLineIndex: event.candidate.sdpMLineIndex ?? null,
      };
      if (this.offerSent) {
        void this.options
          .call("link.candidate", { ...candidate })
          .catch(() => undefined);
      } else {
        this.pending.push(candidate);
      }
    };
    this.pc.onconnectionstatechange = () => {
      const state = this.pc.connectionState;
      if (
        state !== "failed" &&
        state !== "disconnected" &&
        state !== "closed"
      ) {
        return;
      }
      if (this.opened) {
        this.lose("connection_lost");
      } else {
        this.fallback("ice_failed");
      }
    };
    this.timer = setTimeout(() => {
      if (!this.opened && !this.closed) {
        this.fallback("ice_timeout");
      }
    }, options.iceTimeoutMs ?? DEFAULT_ICE_TIMEOUT_MS);
  }

  get isOpen(): boolean {
    return this.opened && !this.closed;
  }

  private onChannelOpen(label: string): void {
    if (this.closed) {
      return;
    }
    this.openChannels.add(label);
    if (this.opened) {
      return;
    }
    for (const name of LABELS) {
      if (!this.openChannels.has(name)) {
        return;
      }
    }
    this.opened = true;
    if (this.timer !== undefined) {
      clearTimeout(this.timer);
      this.timer = undefined;
    }
    this.options.onOpen();
  }

  private acceptDynamicChannel(channel: RTCDataChannel): void {
    if (!channel.label.startsWith("stream:")) {
      return;
    }
    channel.binaryType = "arraybuffer";
    channel.onmessage = (event: MessageEvent) => {
      this.deliverBinary(event.data);
    };
    // The host closes a stream's channel once the stream has been sent.
    channel.onclose = () => {
      this.dynamicChannels.delete(channel);
    };
    this.dynamicChannels.add(channel);
  }

  private deliverBinary(data: unknown): void {
    if (data instanceof ArrayBuffer) {
      this.options.onFilesBinary?.(data);
      return;
    }
    if (ArrayBuffer.isView(data)) {
      const copy = new Uint8Array(
        data.buffer,
        data.byteOffset,
        data.byteLength,
      ).slice();
      this.options.onFilesBinary?.(copy.buffer);
    }
  }

  private onFilesMessage(data: unknown): void {
    this.deliverBinary(data);
  }

  async start(): Promise<void> {
    try {
      const offer = await this.pc.createOffer();
      await this.pc.setLocalDescription(offer);
      const sdp = this.pc.localDescription?.sdp ?? offer.sdp ?? "";
      const answer = await this.options.call("link.offer", { sdp });
      if (this.closed) {
        return;
      }
      const answerSdp =
        typeof answer.answer_sdp === "string" ? answer.answer_sdp : "";
      await this.pc.setRemoteDescription({ type: "answer", sdp: answerSdp });
      const candidates = Array.isArray(answer.candidates)
        ? answer.candidates.filter(
            (item): item is string => typeof item === "string",
          )
        : [];
      for (const candidate of candidates) {
        await this.pc.addIceCandidate({
          candidate,
          sdpMid: "0",
          sdpMLineIndex: 0,
        });
      }
      this.offerSent = true;
      const queued = this.pending.splice(0);
      for (const candidate of queued) {
        void this.options
          .call("link.candidate", { ...candidate })
          .catch(() => undefined);
      }
    } catch {
      this.fallback("signalling_failed");
    }
  }

  sendRpc(text: string): boolean {
    if (!this.opened || this.closed) {
      return false;
    }
    const rpc = this.channels.get("rpc");
    if (rpc === undefined || rpc.readyState !== "open") {
      return false;
    }
    rpc.send(text);
    return true;
  }

  private fallback(reason: string): void {
    if (this.closed || this.opened) {
      return;
    }
    this.lose(reason);
  }

  private lose(reason: string): void {
    if (this.closed) {
      return;
    }
    this.closed = true;
    if (this.timer !== undefined) {
      clearTimeout(this.timer);
      this.timer = undefined;
    }
    this.teardown();
    void this.options.call("link.close", {}).catch(() => undefined);
    this.options.onFallback(reason);
  }

  private teardown(): void {
    for (const channel of [
      ...this.channels.values(),
      ...this.dynamicChannels,
    ]) {
      try {
        channel.close();
      } catch {
        // already closed
      }
    }
    this.dynamicChannels.clear();
    try {
      this.pc.close();
    } catch {
      // already closed
    }
  }

  close(): void {
    if (this.closed) {
      return;
    }
    this.closeLocal();
    void this.options.call("link.close", {}).catch(() => undefined);
  }

  /** Tear down the peer locally without sending `link.close` (renegotiating a new link). */
  closeLocal(): void {
    if (this.closed) {
      return;
    }
    this.closed = true;
    if (this.timer !== undefined) {
      clearTimeout(this.timer);
      this.timer = undefined;
    }
    this.teardown();
  }
}

// --- plan 0080 D3/D4: the edge path -------------------------------------------------------

const PEER_HELLO_PREFIX = "sevn-v1|peer|";

function edgeBase(edgeUrl: string): { ws: string; http: string } {
  const trimmed = edgeUrl.trim().replace(/\/+$/, "");
  let http: string;
  if (trimmed.startsWith("https://") || trimmed.startsWith("http://")) {
    http = trimmed;
  } else if (trimmed.startsWith("wss://")) {
    http = `https://${trimmed.slice("wss://".length)}`;
  } else if (trimmed.startsWith("ws://")) {
    http = `http://${trimmed.slice("ws://".length)}`;
  } else {
    throw new Error("invalid edge url");
  }
  const ws = http.startsWith("https://")
    ? `wss://${http.slice("https://".length)}`
    : `ws://${http.slice("http://".length)}`;
  return { ws, http };
}

/** Sign the peer hello: Ed25519 over `"sevn-v1|peer|" || host_id || device_id || ts || "|" || nonce`. */
export async function signPeerHello(
  deviceKey: DeviceKey,
  hostId: string,
  deviceId: string,
  ts: number,
  nonce: string,
): Promise<string> {
  const message = new TextEncoder().encode(
    `${PEER_HELLO_PREFIX}${hostId}${deviceId}${ts}|${nonce}`,
  );
  return platform().keys.sign(deviceKey, message);
}

export type EdgeTransportOptions = {
  edgeUrl: string;
  hostId: string;
  deviceId: string;
  hostPubkey: string;
  hostPubkeyFp?: string;
  deviceKey: DeviceKey;
  lastSeq?: number;
  iceServers?: RTCIceServer[];
  iceTransportPolicy?: RTCIceTransportPolicy;
  caps?: () => Promise<string[]>;
  onFrame: (channel: "rpc" | "events", text: string) => void;
  onBinary?: (data: ArrayBuffer) => void;
  onVideoTrack?: (stream: MediaStream) => void;
  withVideo?: boolean;
  onOpen: () => void;
  onFallback: (reason: string) => void;
  PeerConnection?: typeof RTCPeerConnection;
  WebSocketImpl?: typeof WebSocket;
  fetchImpl?: typeof fetch;
  iceTimeoutMs?: number;
};

const EDGE_ICE_TIMEOUT_MS = 15_000;

/**
 * Edge WebRTC client (D4/D6): dials the edge peer socket, signs the peer hello, waits until
 * the host accepts it, fetches relay-only TURN credentials, negotiates WebRTC through the
 * edge, then performs the DTLS-bound protocol handshake on the `rpc` channel before
 * reporting open. Host-key pinning failures are a hard `identity_changed` refusal.
 */
export class EdgeWebRtcTransport {
  private readonly options: EdgeTransportOptions;
  private readonly pc: RTCPeerConnection;
  private readonly channels: Map<string, RTCDataChannel>;
  private readonly dynamicChannels = new Set<RTCDataChannel>();
  private readonly openChannels = new Set<string>();
  private readonly pendingLocalCandidates: PendingCandidate[] = [];
  private readonly pendingRemoteCandidates: RTCIceCandidateInit[] = [];
  private readonly preOpenFrames: Array<{
    channel: "rpc" | "events";
    text: string;
  }> = [];
  private ws: WebSocket | null = null;
  private timer: ReturnType<typeof setTimeout> | undefined;
  private opened = false;
  private closed = false;
  private offerSent = false;
  private startedOffer = false;
  private remoteDescriptionSet = false;
  private signalChain: Promise<void> = Promise.resolve();
  private accepted = false;
  private challengeStarted = false;
  private challengeVerified = false;

  constructor(options: EdgeTransportOptions) {
    this.options = options;
    const PeerConnection =
      options.PeerConnection ?? globalThis.RTCPeerConnection;
    this.pc = new PeerConnection({
      iceServers: options.iceServers ?? [],
      // D6: remote edge connections are relay-only; never leak host/srflx candidates.
      iceTransportPolicy: options.iceTransportPolicy ?? "relay",
    });
    attachVideoReceiver(this.pc, options.withVideo, options.onVideoTrack);
    this.channels = new Map();
    this.pc.ondatachannel = (event: RTCDataChannelEvent) => {
      this.acceptDynamicChannel(event.channel);
    };
    for (const label of ["rpc", "events", "files"] as const) {
      const id = label === "rpc" ? 0 : label === "events" ? 1 : 2;
      const channel = this.pc.createDataChannel(label, {
        ordered: true,
        negotiated: true,
        id,
      });
      channel.binaryType = "arraybuffer";
      channel.onopen = () => {
        this.onChannelOpen(label);
      };
      channel.onmessage = (event: MessageEvent) => {
        if (
          label === "files" ||
          event.data instanceof ArrayBuffer ||
          ArrayBuffer.isView(event.data)
        ) {
          this.deliverBinary(event.data);
          return;
        }
        const text = String(event.data);
        if (label === "rpc") {
          this.onRpc(text);
        } else if (this.opened) {
          options.onFrame("events", text);
        } else {
          this.bufferFrame("events", text);
        }
      };
      channel.onclose = () => {
        this.openChannels.delete(label);
        if (this.closed) {
          return;
        }
        this.fail(this.opened ? "connection_lost" : "channel_closed");
      };
      this.channels.set(label, channel);
    }
    this.pc.onicecandidate = (event: RTCPeerConnectionIceEvent) => {
      if (event.candidate === null || event.candidate.candidate === "") {
        return;
      }
      const candidate: PendingCandidate = {
        candidate: event.candidate.candidate,
        sdpMid: event.candidate.sdpMid ?? null,
        sdpMLineIndex: event.candidate.sdpMLineIndex ?? null,
      };
      if (this.offerSent) {
        this.sendSignal({
          type: "candidate",
          candidate: {
            candidate: candidate.candidate,
            sdp_mid: candidate.sdpMid,
            sdp_mline_index: candidate.sdpMLineIndex,
          },
        });
      } else {
        this.pendingLocalCandidates.push(candidate);
      }
    };
    this.pc.onconnectionstatechange = () => {
      if (
        this.closed ||
        !["failed", "disconnected", "closed"].includes(this.pc.connectionState)
      ) {
        return;
      }
      this.fail(this.opened ? "connection_lost" : "ice_failed");
    };
    this.timer = setTimeout(() => {
      if (!this.opened && !this.closed) {
        this.fail("ice_timeout");
      }
    }, options.iceTimeoutMs ?? EDGE_ICE_TIMEOUT_MS);
  }

  async start(): Promise<void> {
    if (this.closed) {
      return;
    }
    try {
      const { ws: base } = edgeBase(this.options.edgeUrl);
      const Socket = this.options.WebSocketImpl ?? globalThis.WebSocket;
      const socket = new Socket(`${base}/v1/peer/${this.options.hostId}`);
      this.ws = socket;
      socket.addEventListener("open", () => {
        void this.onSocketOpen();
      });
      socket.addEventListener("message", (event: MessageEvent) => {
        const data =
          typeof event.data === "string"
            ? event.data
            : new TextDecoder().decode(event.data as ArrayBuffer);
        let parsed: unknown;
        try {
          parsed = JSON.parse(data);
        } catch {
          return;
        }
        if (typeof parsed !== "object" || parsed === null) {
          return;
        }
        const frame = parsed as Record<string, unknown>;
        this.signalChain = this.signalChain
          .then(() => this.onSignal(frame))
          .catch(() => undefined);
      });
      socket.addEventListener("close", (event: CloseEvent) => {
        if (this.closed) {
          return;
        }
        if (event.code === 4003 || event.reason === "revoked") {
          this.fail("revoked");
          return;
        }
        if (event.code === 4001) {
          this.fail("unauthorized");
          return;
        }
        if (!this.opened) {
          this.fail("edge_closed");
        }
      });
    } catch {
      this.fail("signalling_failed");
    }
  }

  private sendSignal(value: Record<string, unknown>): void {
    if (this.ws !== null && this.ws.readyState === 1) {
      this.ws.send(JSON.stringify(value));
    }
  }

  private async onSocketOpen(): Promise<void> {
    try {
      const ts = Math.floor(Date.now() / 1000);
      const nonceBytes = new Uint8Array(16);
      crypto.getRandomValues(nonceBytes);
      const nonce = toBase64Url(nonceBytes);
      this.sendSignal({
        t: "hello",
        device_id: this.options.deviceId,
        ts,
        nonce,
        sig: await signPeerHello(
          this.options.deviceKey,
          this.options.hostId,
          this.options.deviceId,
          ts,
          nonce,
        ),
      });
    } catch (error) {
      if (error instanceof KeyringLocked) {
        this.fail("keyring_locked");
      } else if (error instanceof KeyringUnavailable) {
        this.fail("keyring_unavailable");
      } else {
        this.fail("signalling_failed");
      }
    }
  }

  private async onSignal(frame: Record<string, unknown>): Promise<void> {
    if (this.closed) {
      return;
    }
    if (frame.t === "hello.ok") {
      return;
    }
    if (frame.t === "peer.accepted" || frame.t === "peer.accept") {
      this.accepted = true;
      await this.startOffer();
      return;
    }
    if (frame.t === "peer.rejected") {
      this.fail("unauthorized");
      return;
    }
    if (frame.t === "peer.retry") {
      // The host's TURN credential fetch failed transiently; reconnect with the ordinary
      // backoff instead of treating the paired device as permanently unauthorized or as a
      // browser WebRTC block.
      this.fail("peer_retry");
      return;
    }
    if (frame.type === "answer" && typeof frame.sdp === "string") {
      try {
        await this.pc.setRemoteDescription({ type: "answer", sdp: frame.sdp });
        this.remoteDescriptionSet = true;
        const queued = this.pendingRemoteCandidates.splice(0);
        for (const candidate of queued) {
          await this.addRemoteCandidate(candidate);
        }
      } catch {
        this.fail("signalling_failed");
      }
      return;
    }
    if (frame.type === "candidate") {
      const raw = frame.candidate as
        | { candidate?: unknown; sdp_mid?: unknown; sdp_mline_index?: unknown }
        | string
        | undefined;
      let line = "";
      let mid: string | null = null;
      let index: number | null = null;
      if (typeof raw === "string") {
        line = raw;
      } else if (raw !== undefined && typeof raw.candidate === "string") {
        line = raw.candidate;
        mid = typeof raw.sdp_mid === "string" ? raw.sdp_mid : null;
        index =
          typeof raw.sdp_mline_index === "number" ? raw.sdp_mline_index : null;
      }
      if (!line) {
        return;
      }
      if (mid === null && index === null) {
        // Edge peers negotiate one data-channel section (id 0); a candidate
        // without either identifier is rejected by addIceCandidate().
        mid = "0";
        index = 0;
      }
      const candidate: RTCIceCandidateInit = {
        candidate: line,
        sdpMid: mid,
        sdpMLineIndex: index,
      };
      if (!this.remoteDescriptionSet) {
        this.pendingRemoteCandidates.push(candidate);
      } else {
        await this.addRemoteCandidate(candidate);
      }
    }
  }

  private async addRemoteCandidate(
    candidate: RTCIceCandidateInit,
  ): Promise<void> {
    if (candidate.sdpMid == null && candidate.sdpMLineIndex == null) {
      this.fail("signalling_failed");
      return;
    }
    try {
      await this.pc.addIceCandidate(candidate);
    } catch {
      if (!this.closed) {
        this.fail("signalling_failed");
      }
    }
  }

  private async startOffer(): Promise<void> {
    if (this.startedOffer || this.closed || !this.accepted) {
      return;
    }
    this.startedOffer = true;
    try {
      const { http } = edgeBase(this.options.edgeUrl);
      const fetchImpl = this.options.fetchImpl ?? globalThis.fetch;
      const response = await fetchImpl(`${http}/v1/turn`, {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          host_id: this.options.hostId,
          device_id: this.options.deviceId,
        }),
      });
      if (this.closed) {
        return;
      }
      let iceServers: RTCIceServer[] = this.options.iceServers ?? [];
      if (response.ok) {
        const body = (await response.json()) as {
          urls?: string[];
          username?: string;
          credential?: string;
        };
        if (
          Array.isArray(body.urls) &&
          body.urls.length > 0 &&
          typeof body.username === "string" &&
          typeof body.credential === "string"
        ) {
          iceServers = [
            {
              urls: body.urls,
              username: body.username,
              credential: body.credential,
            },
          ];
        }
      } else {
        // The edge answers 403 only with `unknown_peer`: the host/peer is not currently
        // accepted (host offline or replaced). That is transient and must retry instead of
        // halting the paired device as unauthorized; a revoked device is closed separately
        // with 4003 by the peer socket.
        this.fail(response.status === 403 ? "peer_retry" : "turn_failed");
        return;
      }
      this.pc.setConfiguration({
        iceServers,
        iceTransportPolicy: this.options.iceTransportPolicy ?? "relay",
      });
      const offer = await this.pc.createOffer();
      await this.pc.setLocalDescription(offer);
      if (this.closed) {
        return;
      }
      this.sendSignal({
        type: "offer",
        sdp: this.pc.localDescription?.sdp ?? offer.sdp ?? "",
      });
      this.offerSent = true;
      const queued = this.pendingLocalCandidates.splice(0);
      for (const candidate of queued) {
        this.sendSignal({
          type: "candidate",
          candidate: {
            candidate: candidate.candidate,
            sdp_mid: candidate.sdpMid,
            sdp_mline_index: candidate.sdpMLineIndex,
          },
        });
      }
    } catch {
      this.fail("signalling_failed");
    }
  }

  private onChannelOpen(label: string): void {
    if (this.closed) {
      return;
    }
    this.openChannels.add(label);
    if (
      !(["rpc", "events", "files"] as const).every((name) =>
        this.openChannels.has(name),
      )
    ) {
      return;
    }
    void this.sendProtocolHello();
  }

  private async sendProtocolHello(): Promise<void> {
    const rpc = this.channels.get("rpc");
    if (rpc === undefined || rpc.readyState !== "open") {
      return;
    }
    let caps: string[] = [];
    try {
      caps = (await this.options.caps?.()) ?? [];
    } catch {
      caps = [];
    }
    if (this.closed) {
      return;
    }
    rpc.send(
      JSON.stringify({
        t: "hello",
        proto: [1, 1],
        client: "web",
        device: this.options.deviceId,
        last_seq: this.options.lastSeq ?? 0,
        caps,
      }),
    );
  }

  private acceptDynamicChannel(channel: RTCDataChannel): void {
    if (!channel.label.startsWith("stream:")) {
      return;
    }
    channel.binaryType = "arraybuffer";
    channel.onmessage = (event: MessageEvent) => {
      this.deliverBinary(event.data);
    };
    channel.onclose = () => {
      this.dynamicChannels.delete(channel);
    };
    this.dynamicChannels.add(channel);
  }

  private bufferFrame(channel: "rpc" | "events", text: string): void {
    if (!this.closed) {
      this.preOpenFrames.push({ channel, text });
    }
  }

  private flushPreOpenFrames(): void {
    for (const frame of this.preOpenFrames.splice(0)) {
      if (this.closed) {
        return;
      }
      this.options.onFrame(frame.channel, frame.text);
    }
  }

  private onRpc(text: string): void {
    if (this.opened) {
      this.options.onFrame("rpc", text);
      return;
    }
    let frame: Record<string, unknown>;
    try {
      const parsed: unknown = JSON.parse(text);
      if (typeof parsed !== "object" || parsed === null) {
        return;
      }
      frame = parsed as Record<string, unknown>;
    } catch {
      return;
    }
    if (frame.t === "challenge") {
      if (this.challengeStarted || this.challengeVerified || this.opened) {
        this.fail("identity_changed");
        return;
      }
      this.challengeStarted = true;
      void this.answerChallenge(frame);
      return;
    }
    if (frame.t === "welcome") {
      if (this.opened || this.closed) {
        return;
      }
      if (!this.challengeVerified) {
        this.fail("identity_changed");
        return;
      }
      this.opened = true;
      if (this.timer !== undefined) {
        clearTimeout(this.timer);
        this.timer = undefined;
      }
      this.options.onOpen();
      this.options.onFrame("rpc", text);
      this.flushPreOpenFrames();
      return;
    }
    this.bufferFrame("rpc", text);
  }

  private async answerChallenge(
    challenge: Record<string, unknown>,
  ): Promise<void> {
    if (
      typeof challenge.host !== "string" ||
      typeof challenge.nonce !== "string" ||
      typeof challenge.host_sig !== "string"
    ) {
      this.fail("identity_changed");
      return;
    }
    try {
      if (this.options.hostPubkeyFp !== undefined) {
        const pinned = await fingerprint(this.options.hostPubkey);
        if (pinned !== this.options.hostPubkeyFp) {
          this.fail("identity_changed");
          return;
        }
      }
      const prints = await readDtlsFingerprints(this.pc);
      const auth = await answerDtlsChallenge({
        challenge: {
          nonce: challenge.nonce,
          host: challenge.host,
          host_sig: challenge.host_sig,
        },
        expectedHostId: this.options.hostId,
        hostPubkey: this.options.hostPubkey,
        deviceKey: this.options.deviceKey,
        localFp: prints.local,
        remoteFp: prints.remote,
      });
      if (this.closed) {
        return;
      }
      this.challengeVerified = true;
      this.channels.get("rpc")?.send(JSON.stringify(auth));
    } catch (error) {
      if (error instanceof HandshakeRejected) {
        this.fail("identity_changed");
      } else if (error instanceof KeyringLocked) {
        this.fail("keyring_locked");
      } else if (error instanceof KeyringUnavailable) {
        this.fail("keyring_unavailable");
      } else {
        this.fail("handshake_failed");
      }
    }
  }

  private deliverBinary(data: unknown): void {
    if (data instanceof ArrayBuffer) {
      this.options.onBinary?.(data);
      return;
    }
    if (ArrayBuffer.isView(data)) {
      const copy = new Uint8Array(
        data.buffer,
        data.byteOffset,
        data.byteLength,
      ).slice();
      this.options.onBinary?.(copy.buffer);
    }
  }

  private fail(reason: string): void {
    if (this.closed) {
      return;
    }
    this.closed = true;
    if (this.timer !== undefined) {
      clearTimeout(this.timer);
      this.timer = undefined;
    }
    this.teardown();
    this.options.onFallback(reason);
  }

  sendRpc(text: string): boolean {
    if (!this.opened || this.closed) {
      return false;
    }
    const rpc = this.channels.get("rpc");
    if (rpc === undefined || rpc.readyState !== "open") {
      return false;
    }
    rpc.send(text);
    return true;
  }

  sendEvent(text: string): boolean {
    if (!this.opened || this.closed) {
      return false;
    }
    const events = this.channels.get("events");
    if (events === undefined || events.readyState !== "open") {
      return false;
    }
    events.send(text);
    return true;
  }

  sendBinary(data: ArrayBuffer): boolean {
    if (!this.opened || this.closed) {
      return false;
    }
    const rpc = this.channels.get("rpc");
    if (rpc === undefined || rpc.readyState !== "open") {
      return false;
    }
    rpc.send(data);
    return true;
  }

  get bufferedAmount(): number {
    return this.channels.get("rpc")?.bufferedAmount ?? 0;
  }

  private teardown(): void {
    this.preOpenFrames.length = 0;
    for (const channel of [
      ...this.channels.values(),
      ...this.dynamicChannels,
    ]) {
      try {
        channel.close();
      } catch {
        // already closed
      }
    }
    this.dynamicChannels.clear();
    try {
      this.pc.close();
    } catch {
      // already closed
    }
    if (this.ws !== null) {
      try {
        this.ws.close();
      } catch {
        // already closed
      }
    }
  }

  close(): void {
    if (this.closed) {
      return;
    }
    this.closed = true;
    if (this.timer !== undefined) {
      clearTimeout(this.timer);
      this.timer = undefined;
    }
    this.teardown();
  }
}
