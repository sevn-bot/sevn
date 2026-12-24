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
    const withVideo = this.pc as RTCPeerConnection & {
      addTransceiver?: (
        kind: string,
        init?: {
          direction?: "recvonly" | "sendonly" | "sendrecv" | "inactive";
        },
      ) => unknown;
    };
    if (
      options.withVideo === true &&
      typeof withVideo.addTransceiver === "function"
    ) {
      withVideo.addTransceiver("video", { direction: "recvonly" });
    }
    this.pc.ontrack = (event: RTCTrackEvent) => {
      if (
        event.track.kind !== "video" ||
        this.options.onVideoTrack === undefined
      ) {
        return;
      }
      const stream = event.streams[0] ?? new MediaStream([event.track]);
      this.options.onVideoTrack(stream);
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
