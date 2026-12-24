/** Local WebRTC transport upgrade through sevn-link (plan 0065 D7). */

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
    this.closed = true;
    if (this.timer !== undefined) {
      clearTimeout(this.timer);
      this.timer = undefined;
    }
    this.teardown();
    void this.options.call("link.close", {}).catch(() => undefined);
  }
}

// --- plan 0080 D3/D4: the edge path -------------------------------------------------------

import { answerDtlsChallenge, readDtlsFingerprints } from "../handshake.ts";
import type { DeviceKey } from "../keys.ts";
import { platform } from "../platform.ts";

const PEER_HELLO_PREFIX = "sevn-v1|peer|";

function edgeSocketUrl(edgeUrl: string, hostId: string): string {
  const trimmed = edgeUrl.trim().replace(/\/+$/, "");
  const base = trimmed.startsWith("https://")
    ? `wss://${trimmed.slice("https://".length)}`
    : trimmed.startsWith("http://")
      ? `ws://${trimmed.slice("http://".length)}`
      : trimmed;
  if (!base.startsWith("ws://") && !base.startsWith("wss://")) {
    throw new Error("invalid edge url");
  }
  return `${base}/v1/peer/${hostId}`;
}

/** Sign the peer hello: Ed25519 over `"sevn-v1|peer|" || host_id || device_id || ts`. */
export async function signPeerHello(
  deviceKey: DeviceKey,
  hostId: string,
  deviceId: string,
  ts: number,
): Promise<string> {
  const message = new TextEncoder().encode(
    `${PEER_HELLO_PREFIX}${hostId}${deviceId}${ts}`,
  );
  return platform().keys.sign(deviceKey, message);
}

export type EdgeTransportOptions = {
  edgeUrl: string;
  hostId: string;
  deviceId: string;
  hostPubkey: string;
  deviceKey: DeviceKey;
  lastSeq?: number;
  iceServers?: RTCIceServer[];
  onFrame: (channel: "rpc" | "events", text: string) => void;
  onBinary?: (data: ArrayBuffer) => void;
  onOpen: () => void;
  onFallback: (reason: string) => void;
  PeerConnection?: typeof RTCPeerConnection;
  WebSocketImpl?: typeof WebSocket;
  iceTimeoutMs?: number;
};

/**
 * Edge WebRTC client (D4): dials the edge peer socket, signs the peer hello, negotiates
 * WebRTC through the edge relay, then performs the DTLS-bound protocol handshake on the
 * `rpc` channel before reporting open. A fingerprint mismatch closes with 4001 and reports
 * `unauthorized` (never retried silently).
 */
export class EdgeWebRtcTransport {
  private readonly options: EdgeTransportOptions;
  private readonly pc: RTCPeerConnection;
  private readonly channels: Map<string, RTCDataChannel>;
  private readonly openChannels = new Set<string>();
  private ws: WebSocket | null = null;
  private timer: ReturnType<typeof setTimeout> | undefined;
  private opened = false;
  private closed = false;

  constructor(options: EdgeTransportOptions) {
    this.options = options;
    const PeerConnection =
      options.PeerConnection ?? globalThis.RTCPeerConnection;
    this.pc = new PeerConnection({ iceServers: options.iceServers ?? [] });
    this.channels = new Map();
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
        if (label === "files") {
          this.deliverBinary(event.data);
          return;
        }
        const text = String(event.data);
        if (label === "rpc") {
          this.onRpc(text);
        } else if (this.opened) {
          options.onFrame("events", text);
        }
      };
      this.channels.set(label, channel);
    }
    this.pc.onicecandidate = (event: RTCPeerConnectionIceEvent) => {
      if (event.candidate === null || this.ws === null) {
        return;
      }
      this.sendSignal({
        type: "candidate",
        candidate: {
          candidate: event.candidate.candidate,
          sdp_mid: event.candidate.sdpMid ?? null,
          sdp_mline_index: event.candidate.sdpMLineIndex ?? null,
        },
      });
    };
    this.pc.onconnectionstatechange = () => {
      if (
        !this.opened &&
        !this.closed &&
        ["failed", "disconnected", "closed"].includes(this.pc.connectionState)
      ) {
        this.fail("ice_failed");
      }
    };
    this.timer = setTimeout(() => {
      if (!this.opened && !this.closed) {
        this.fail("ice_timeout");
      }
    }, options.iceTimeoutMs ?? DEFAULT_ICE_TIMEOUT_MS);
  }

  async start(): Promise<void> {
    try {
      const Socket = this.options.WebSocketImpl ?? globalThis.WebSocket;
      const socket = new Socket(
        edgeSocketUrl(this.options.edgeUrl, this.options.hostId),
      );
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
        void this.onSignal(frame);
      });
      socket.addEventListener("close", () => {
        if (!this.closed) {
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
      this.sendSignal({
        t: "hello",
        device_id: this.options.deviceId,
        ts,
        sig: await signPeerHello(
          this.options.deviceKey,
          this.options.hostId,
          this.options.deviceId,
          ts,
        ),
      });
      const offer = await this.pc.createOffer();
      await this.pc.setLocalDescription(offer);
      this.sendSignal({
        type: "offer",
        sdp: this.pc.localDescription?.sdp ?? offer.sdp ?? "",
      });
    } catch {
      this.fail("signalling_failed");
    }
  }

  private async onSignal(frame: Record<string, unknown>): Promise<void> {
    if (this.closed) {
      return;
    }
    if (frame.t === "hello.ok" || frame.t === "peer.accept") {
      return;
    }
    if (frame.type === "answer" && typeof frame.sdp === "string") {
      try {
        await this.pc.setRemoteDescription({ type: "answer", sdp: frame.sdp });
      } catch {
        this.fail("signalling_failed");
      }
      return;
    }
    if (frame.type === "candidate") {
      const candidate = frame.candidate as
        | { candidate?: unknown; sdp_mid?: unknown; sdp_mline_index?: unknown }
        | undefined;
      const line =
        typeof candidate?.candidate === "string" ? candidate.candidate : "";
      if (line) {
        try {
          await this.pc.addIceCandidate({
            candidate: line,
            sdpMid:
              typeof candidate?.sdp_mid === "string" ? candidate.sdp_mid : null,
            sdpMLineIndex:
              typeof candidate?.sdp_mline_index === "number"
                ? candidate.sdp_mline_index
                : null,
          });
        } catch {
          // ignore malformed candidates
        }
      }
    }
  }

  private onChannelOpen(label: string): void {
    this.openChannels.add(label);
    if (this.openChannels.size < 3) {
      return;
    }
    const rpc = this.channels.get("rpc");
    if (rpc !== undefined && rpc.readyState === "open") {
      rpc.send(
        JSON.stringify({
          t: "hello",
          proto: [1, 1],
          client: "web",
          device: this.options.deviceId,
          last_seq: this.options.lastSeq ?? 0,
          caps: [],
        }),
      );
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
      void this.answer(frame);
      return;
    }
    if (frame.t === "welcome") {
      this.finishOpen();
    }
  }

  private async answer(challenge: Record<string, unknown>): Promise<void> {
    if (
      typeof challenge.host !== "string" ||
      typeof challenge.nonce !== "string" ||
      typeof challenge.host_sig !== "string"
    ) {
      this.fail("unauthorized");
      return;
    }
    try {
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
      this.channels.get("rpc")?.send(JSON.stringify(auth));
    } catch (error) {
      const code =
        typeof error === "object" && error !== null && "closeCode" in error
          ? (error as { closeCode?: unknown }).closeCode
          : undefined;
      this.fail(code === 4001 ? "unauthorized" : "handshake_failed");
    }
  }

  private finishOpen(): void {
    if (this.opened || this.closed) {
      return;
    }
    this.opened = true;
    if (this.timer !== undefined) {
      clearTimeout(this.timer);
      this.timer = undefined;
    }
    this.options.onOpen();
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

  private teardown(): void {
    for (const channel of this.channels.values()) {
      try {
        channel.close();
      } catch {
        // already closed
      }
    }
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
