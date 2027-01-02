import { expect, test, vi } from "vitest";

const url = "ws://127.0.0.1:9876/ws";

type Frame = Record<string, unknown>;

type Connection = {
  call: (method: string, params: Record<string, unknown>) => Promise<unknown>;
  onEvent: (
    handler: (event: {
      s: number;
      k: string;
      d: Record<string, unknown>;
    }) => void,
  ) => void;
  onStatus: (handler: (status: string) => void) => void;
  enableScreenVideo?: () => Promise<void>;
  close: () => void;
};

type Connect = (options: {
  url: string;
  token?: string;
  lastSeq?: number;
  transport?: "auto" | "ws";
  iceTimeoutMs?: number;
  screenVideoDrainMs?: number;
}) => Promise<Connection>;

class FakeChannel {
  label: string;
  id: number | undefined;
  readyState = "connecting";
  binaryType = "blob";
  onopen: ((event: unknown) => void) | null = null;
  onclose: ((event: unknown) => void) | null = null;
  onmessage: ((event: { data: unknown }) => void) | null = null;
  sent: string[] = [];
  closed = false;
  constructor(label: string, id: number | undefined) {
    this.label = label;
    this.id = id;
  }
  send(data: string | ArrayBuffer): void {
    this.sent.push(String(data));
  }
  close(): void {
    this.closed = true;
    this.readyState = "closed";
  }
  open(): void {
    this.readyState = "open";
    this.onopen?.({});
  }
}

class FakePeerConnection {
  static instances: FakePeerConnection[] = [];
  channels: FakeChannel[] = [];
  localDescription: { type: string; sdp: string } | null = null;
  remoteDescription: { type: string; sdp: string } | null = null;
  remoteCandidates: unknown[] = [];
  onicecandidate: ((event: { candidate: unknown }) => void) | null = null;
  onconnectionstatechange: (() => void) | null = null;
  ondatachannel: ((event: { channel: FakeChannel }) => void) | null = null;
  ontrack:
    | ((event: { track: { kind: string }; streams?: MediaStream[] }) => void)
    | null = null;
  addedTransceivers: Array<{ kind: string; direction?: string }> = [];
  connectionState = "new";
  closed = false;
  constructor() {
    FakePeerConnection.instances.push(this);
  }
  createDataChannel(label: string, options?: { id?: number }) {
    const channel = new FakeChannel(label, options?.id);
    this.channels.push(channel);
    return channel;
  }
  addTransceiver(
    kind: string,
    init?: { direction?: string },
  ): Record<string, never> {
    this.addedTransceivers.push({ kind, direction: init?.direction });
    return {};
  }
  async createOffer() {
    return { type: "offer", sdp: "v=0 offer" };
  }
  async setLocalDescription(description: { type: string; sdp: string }) {
    this.localDescription = description;
  }
  async setRemoteDescription(description: { type: string; sdp: string }) {
    this.remoteDescription = description;
  }
  async addIceCandidate(candidate: unknown) {
    this.remoteCandidates.push(candidate);
  }
  close() {
    this.closed = true;
    this.connectionState = "closed";
  }
  openAll() {
    for (const channel of this.channels) {
      channel.open();
    }
  }
  channel(label: string): FakeChannel {
    const found = this.channels.find((item) => item.label === label);
    if (found === undefined) {
      throw new Error(`missing channel ${label}`);
    }
    return found;
  }
}

class FakeEdgeSocket {
  static instances: FakeEdgeSocket[] = [];
  readyState = 0;
  private listeners = new Map<
    string,
    Array<(event: Record<string, unknown>) => void>
  >();
  constructor(public url: string) {
    FakeEdgeSocket.instances.push(this);
  }
  addEventListener(
    type: string,
    listener: (event: Record<string, unknown>) => void,
  ): void {
    const list = this.listeners.get(type) ?? [];
    list.push(listener);
    this.listeners.set(type, list);
  }
  removeEventListener(
    type: string,
    listener: (event: Record<string, unknown>) => void,
  ): void {
    this.listeners.set(
      type,
      (this.listeners.get(type) ?? []).filter((item) => item !== listener),
    );
  }
  send(_data: string): void {}
  close(): void {
    this.readyState = 3;
  }
  emit(type: string, event: Record<string, unknown>): void {
    for (const listener of [...(this.listeners.get(type) ?? [])]) {
      listener(event);
    }
  }
  open(): void {
    this.readyState = 1;
    this.emit("open", {});
  }
  message(value: Record<string, unknown>): void {
    this.emit("message", { data: JSON.stringify(value) });
  }
}

type MockSocket = {
  on: (event: "message", handler: (data: unknown) => void) => void;
  send: (data: string) => void;
  close: () => void;
};

type MockServer = {
  on: (event: "connection", handler: (socket: MockSocket) => void) => void;
  stop: () => void;
};

async function loadClient(): Promise<{
  connect: Connect;
  onScreenVideo: (handler: (stream: MediaStream | null) => void) => () => void;
}> {
  return import("../../src/client/index.ts");
}

async function loadMock(): Promise<{
  Server: new (address: string) => MockServer;
  WebSocket: unknown;
}> {
  return import("mock-socket");
}

function welcome(caps: string[] = []): string {
  return JSON.stringify({
    t: "welcome",
    proto: 1,
    host_seq: 0,
    caps,
  });
}

function frameOf(data: unknown): Frame {
  return JSON.parse(String(data)) as Frame;
}

async function setupHost(caps: string[] = ["link"]): Promise<{
  server: MockServer;
  wsRequests: Frame[];
  socket: () => MockSocket | undefined;
}> {
  const { Server, WebSocket } = await loadMock();
  vi.stubGlobal("WebSocket", WebSocket);
  vi.stubGlobal("RTCPeerConnection", FakePeerConnection);
  FakePeerConnection.instances = [];
  const server = new Server(url);
  const wsRequests: Frame[] = [];
  let socket: MockSocket | undefined;
  server.on("connection", (next) => {
    socket = next;
    next.on("message", (data) => {
      const frame = frameOf(data);
      if (frame.t === "hello") {
        next.send(welcome(caps));
        return;
      }
      if (frame.t === "req") {
        wsRequests.push(frame);
        const method = String(frame.m);
        if (method === "link.offer") {
          next.send(
            JSON.stringify({
              t: "res",
              id: frame.id,
              r: {
                answer_sdp: "v=0 answer",
                candidates: ["candidate:1 1 udp 1 127.0.0.1 41000 typ host"],
              },
            }),
          );
        } else if (method === "link.candidate" || method === "link.close") {
          next.send(
            JSON.stringify({ t: "res", id: frame.id, r: { ok: true } }),
          );
        } else if (method === "system.ping") {
          next.send(JSON.stringify({ t: "res", id: frame.id, r: { seq: 7 } }));
        }
      }
    });
  });
  return { server, wsRequests, socket: () => socket };
}

type LoggedEvent = {
  s: number;
  k: string;
  d: Record<string, unknown>;
};

async function openFirstLink(connection: Connection): Promise<{
  pc: FakePeerConnection;
  events: LoggedEvent[];
}> {
  const events: LoggedEvent[] = [];
  connection.onEvent((event) => events.push(event));
  await vi.waitFor(() => {
    if (FakePeerConnection.instances.length !== 1) {
      throw new Error("waiting for RTCPeerConnection");
    }
  });
  const pc = FakePeerConnection.instances[0];
  if (pc === undefined) {
    throw new Error("missing RTCPeerConnection");
  }
  await vi.waitFor(() => {
    if (pc.remoteDescription === null) {
      throw new Error("waiting for remote answer");
    }
  });
  pc.openAll();
  await vi.waitFor(() => {
    if (!events.some((event) => event.k === "transport.webrtc")) {
      throw new Error("waiting for transport.webrtc");
    }
  });
  return { pc, events };
}

test("auto upgrades when caps.link", async () => {
  const { connect } = await loadClient();
  const { server } = await setupHost(["link"]);
  try {
    const events: Array<{ s: number; k: string; d: Record<string, unknown> }> =
      [];
    const connection = await connect({ url, token: "tok" });
    connection.onEvent((event) => events.push(event));
    await vi.waitFor(() => {
      if (FakePeerConnection.instances.length !== 1) {
        throw new Error("waiting for RTCPeerConnection");
      }
    });
    const pc = FakePeerConnection.instances[0];
    await vi.waitFor(() => {
      if (pc.remoteDescription === null) {
        throw new Error("waiting for remote answer");
      }
    });
    expect(pc.remoteDescription.sdp).toBe("v=0 answer");
    expect(pc.channels.map((item) => item.label)).toEqual([
      "rpc",
      "events",
      "files",
    ]);
    expect(pc.remoteCandidates.length).toBe(1);
    pc.openAll();
    await vi.waitFor(() => {
      if (!events.some((event) => event.k === "transport.webrtc")) {
        throw new Error("waiting for transport.webrtc event");
      }
    });
    connection.close();
  } finally {
    server.stop();
    vi.unstubAllGlobals();
  }
});

test("falls back to ws after ice timeout", async () => {
  const { connect } = await loadClient();
  const { server, wsRequests } = await setupHost(["link"]);
  try {
    const events: Array<{ s: number; k: string; d: Record<string, unknown> }> =
      [];
    const connection = await connect({ url, token: "tok", iceTimeoutMs: 25 });
    connection.onEvent((event) => events.push(event));
    await vi.waitFor(() => {
      if (!events.some((event) => event.k === "transport.fallback")) {
        throw new Error("waiting for transport.fallback");
      }
    });
    const result = await connection.call("system.ping", {
      note: "hi",
      op_id: "op_1",
    });
    expect(result).toEqual({ seq: 7 });
    expect(
      wsRequests.some(
        (frame) => frame.t === "req" && frame.m === "system.ping",
      ),
    ).toBe(true);
    connection.close();
  } finally {
    server.stop();
    vi.unstubAllGlobals();
  }
});

test("rpc moves to datachannel after open", async () => {
  const { connect } = await loadClient();
  const { server, wsRequests } = await setupHost(["link"]);
  try {
    const connection = await connect({ url, token: "tok" });
    await vi.waitFor(() => {
      if (FakePeerConnection.instances.length !== 1) {
        throw new Error("waiting for RTCPeerConnection");
      }
    });
    const pc = FakePeerConnection.instances[0];
    await vi.waitFor(() => {
      if (pc.remoteDescription === null) {
        throw new Error("waiting for remote answer");
      }
    });
    pc.openAll();
    const pending = connection.call("system.ping", {
      note: "hi",
      op_id: "op_2",
    });
    await vi.waitFor(() => {
      if (pc.channel("rpc").sent.length === 0) {
        throw new Error("waiting for request on rpc channel");
      }
    });
    expect(wsRequests.some((frame) => frame.m === "system.ping")).toBe(false);
    const request = frameOf(pc.channel("rpc").sent[0]);
    expect(request.m).toBe("system.ping");
    const rpc = pc.channel("rpc");
    const handler = rpc.onmessage;
    if (handler === null) {
      throw new Error("rpc onmessage missing");
    }
    handler({
      data: JSON.stringify({ t: "res", id: request.id, r: { seq: 9 } }),
    });
    await expect(pending).resolves.toEqual({ seq: 9 });
    connection.close();
  } finally {
    server.stop();
    vi.unstubAllGlobals();
  }
});

test("rejects in-flight rpc requests and falls back when the link closes", async () => {
  const { connect } = await loadClient();
  const { server, wsRequests } = await setupHost(["link"]);
  try {
    const events: Array<{ s: number; k: string; d: Record<string, unknown> }> =
      [];
    const connection = await connect({ url, token: "tok" });
    connection.onEvent((event) => events.push(event));
    await vi.waitFor(() => {
      if (FakePeerConnection.instances.length !== 1) {
        throw new Error("waiting for RTCPeerConnection");
      }
    });
    const pc = FakePeerConnection.instances[0];
    await vi.waitFor(() => {
      if (pc.remoteDescription === null) {
        throw new Error("waiting for remote answer");
      }
    });
    pc.openAll();
    await vi.waitFor(() => {
      if (!events.some((event) => event.k === "transport.webrtc")) {
        throw new Error("waiting for transport.webrtc");
      }
    });
    const pending = connection.call("system.ping", {
      note: "hi",
      op_id: "op_link_close",
    });
    await vi.waitFor(() => {
      if (pc.channel("rpc").sent.length === 0) {
        throw new Error("waiting for rpc send");
      }
    });
    pc.channel("rpc").onclose?.({});
    await expect(pending).rejects.toThrow();
    await vi.waitFor(() => {
      if (!events.some((event) => event.k === "transport.fallback")) {
        throw new Error("waiting for transport.fallback");
      }
    });
    const result = await connection.call("system.ping", {
      note: "hi",
      op_id: "op_ws_after",
    });
    expect(result).toEqual({ seq: 7 });
    expect(
      wsRequests.some(
        (frame) => frame.t === "req" && frame.m === "system.ping",
      ),
    ).toBe(true);
    connection.close();
  } finally {
    server.stop();
    vi.unstubAllGlobals();
  }
});

test("routes in-band stream data channels to the binary consumer", async () => {
  const { WebRtcTransport } = await import(
    "../../src/client/transports/webrtc.ts"
  );
  vi.stubGlobal("RTCPeerConnection", FakePeerConnection);
  FakePeerConnection.instances = [];
  const chunks: ArrayBuffer[] = [];
  const transport = new WebRtcTransport({
    call: async () => ({}),
    onRpcText: () => undefined,
    onEventsText: () => undefined,
    onFilesBinary: (data) => chunks.push(data),
    onOpen: () => undefined,
    onFallback: () => undefined,
    PeerConnection: FakePeerConnection as unknown as typeof RTCPeerConnection,
  });
  const pc = FakePeerConnection.instances[0];
  expect(pc.ondatachannel).not.toBeNull();
  const dynamic = new FakeChannel("stream:abc", undefined);
  pc.ondatachannel?.({ channel: dynamic });
  expect(dynamic.binaryType).toBe("arraybuffer");
  const bytes = new Uint8Array([1, 2, 3]);
  dynamic.onmessage?.({ data: bytes.buffer });
  expect(chunks).toHaveLength(1);
  expect(new Uint8Array(chunks[0])).toEqual(bytes);
  const finished = new FakeChannel("stream:done", undefined);
  pc.ondatachannel?.({ channel: finished });
  finished.onclose?.({});
  transport.close();
  expect(dynamic.closed).toBe(true);
  // A channel the host already closed is forgotten, not kept until teardown.
  expect(finished.closed).toBe(false);
  vi.unstubAllGlobals();
});

test("replies to device calls over the link rpc channel", async () => {
  const { connect } = await loadClient();
  const { server, wsRequests } = await setupHost(["link"]);
  try {
    const events: Array<{ s: number; k: string; d: Record<string, unknown> }> =
      [];
    const connection = await connect({ url, token: "tok" });
    connection.onEvent((event) => events.push(event));
    await vi.waitFor(() => {
      if (FakePeerConnection.instances.length !== 1) {
        throw new Error("waiting for RTCPeerConnection");
      }
    });
    const pc = FakePeerConnection.instances[0];
    await vi.waitFor(() => {
      if (pc.remoteDescription === null) {
        throw new Error("waiting for remote answer");
      }
    });
    pc.openAll();
    await vi.waitFor(() => {
      if (!events.some((event) => event.k === "transport.webrtc")) {
        throw new Error("waiting for transport.webrtc");
      }
    });
    const rpc = pc.channel("rpc");
    const before = rpc.sent.length;
    rpc.onmessage?.({
      data: JSON.stringify({
        t: "device.call",
        call_id: "call_1",
        cap: "device.unknown",
        action: "read",
        args: {},
        bot_id: "bot_1",
        turn_id: "turn_1",
      }),
    });
    await vi.waitFor(() => {
      const replies = rpc.sent
        .slice(before)
        .map((item) => JSON.parse(item) as Frame)
        .filter((frame) => frame.t === "device.result");
      if (replies.length !== 1) {
        throw new Error("waiting for device.result on rpc");
      }
    });
    expect(
      wsRequests.some((frame) =>
        JSON.stringify(frame).includes("device.result"),
      ),
    ).toBe(false);
    connection.close();
  } finally {
    server.stop();
    vi.unstubAllGlobals();
  }
});

test("enableScreenVideo rejects without the link capability", async () => {
  const { connect } = await loadClient();
  const { server } = await setupHost([]);
  try {
    const connection = await connect({ url, token: "tok" });
    await expect(connection.enableScreenVideo?.()).rejects.toThrow(/sevn-link/);
    connection.close();
  } finally {
    server.stop();
    vi.unstubAllGlobals();
  }
});

test("enableScreenVideo rejects when the WebRTC link falls back", async () => {
  const { connect } = await loadClient();
  const { server } = await setupHost(["link"]);
  try {
    const connection = await connect({
      url,
      token: "tok",
      iceTimeoutMs: 25,
    });
    await expect(connection.enableScreenVideo?.()).rejects.toThrow(
      /video link unavailable/i,
    );
    connection.close();
  } finally {
    server.stop();
    vi.unstubAllGlobals();
  }
});

test("enableScreenVideo during a pending link retry does not start a second peer", async () => {
  const { connect } = await loadClient();
  const { server } = await setupHost(["link"]);
  try {
    const events: Array<{ s: number; k: string; d: Record<string, unknown> }> =
      [];
    const connection = await connect({ url, token: "tok" });
    connection.onEvent((event) => events.push(event));
    await vi.waitFor(() => {
      if (FakePeerConnection.instances.length !== 1) {
        throw new Error("waiting for RTCPeerConnection");
      }
    });
    const first = FakePeerConnection.instances[0];
    await vi.waitFor(() => {
      if (first.remoteDescription === null) {
        throw new Error("waiting for remote answer");
      }
    });
    first.openAll();
    await vi.waitFor(() => {
      if (!events.some((event) => event.k === "transport.webrtc")) {
        throw new Error("waiting for transport.webrtc");
      }
    });
    first.channel("rpc").onclose?.({});
    await vi.waitFor(() => {
      if (!events.some((event) => event.k === "transport.fallback")) {
        throw new Error("waiting for transport.fallback");
      }
    });

    const video = connection.enableScreenVideo?.();
    await vi.waitFor(() => {
      if (FakePeerConnection.instances.length !== 2) {
        throw new Error("waiting for the reconfigured peer");
      }
    });
    const second = FakePeerConnection.instances[1];
    await vi.waitFor(() => {
      if (second.remoteDescription === null) {
        throw new Error("waiting for remote answer");
      }
    });
    second.openAll();
    await video;
    await new Promise((resolve) => setTimeout(resolve, 1100));
    expect(FakePeerConnection.instances).toHaveLength(2);
    expect(first.closed).toBe(true);
    connection.close();
  } finally {
    server.stop();
    vi.unstubAllGlobals();
  }
});

test("enableScreenVideo negotiates the local link on a direct edge connection", async () => {
  const { openConnection } = await import("../../src/client/connection.ts");
  const { newDeviceKey, newHostKey } = await import("../support/direct.ts");
  const device = await newDeviceKey();
  const host = await newHostKey();
  const { server, wsRequests } = await setupHost(["link"]);
  try {
    const { connection, ready } = openConnection({
      url,
      device: {
        id: "dev_edge",
        key: device.pair.privateKey,
        hostPubkey: host.pubkey,
        hostFp: host.fp,
      },
      edge: { edgeUrl: "https://edge.example", hostId: "host_edge" },
      preferDirect: true,
    });
    await ready;
    const video = connection.enableScreenVideo?.();
    await vi.waitFor(() => {
      if (FakePeerConnection.instances.length !== 1) {
        throw new Error("waiting for local link peer");
      }
    });
    const pc = FakePeerConnection.instances[0];
    await vi.waitFor(() => {
      if (pc.remoteDescription === null) {
        throw new Error("waiting for remote answer");
      }
    });
    pc.openAll();
    await video;
    expect(
      wsRequests.some((frame) => frame.t === "req" && frame.m === "link.offer"),
    ).toBe(true);
    expect(FakePeerConnection.instances).toHaveLength(1);
    connection.close();
  } finally {
    server.stop();
    vi.unstubAllGlobals();
  }
});

test("enableScreenVideo waits for a pending link call before switching", async () => {
  const { connect } = await loadClient();
  const { server } = await setupHost(["link"]);
  try {
    const connection = await connect({ url, token: "tok" });
    const { pc } = await openFirstLink(connection);
    const rpc = pc.channel("rpc");
    const pending = connection.call("system.ping", {
      note: "pending",
      op_id: "op_pending",
    });
    await vi.waitFor(() => {
      if (rpc.sent.length === 0) {
        throw new Error("waiting for link request");
      }
    });
    const request = frameOf(rpc.sent[0]);
    expect(request.m).toBe("system.ping");
    const video = connection.enableScreenVideo?.();
    expect(video).toBeDefined();
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(FakePeerConnection.instances).toHaveLength(1);
    expect(pc.closed).toBe(false);
    expect(rpc.closed).toBe(false);
    rpc.onmessage?.({
      data: JSON.stringify({ t: "res", id: request.id, r: { seq: 41 } }),
    });
    await expect(pending).resolves.toEqual({ seq: 41 });
    await vi.waitFor(() => {
      if (FakePeerConnection.instances.length !== 2) {
        throw new Error("waiting for the video peer");
      }
    });
    const second = FakePeerConnection.instances[1];
    if (second === undefined) {
      throw new Error("missing video peer");
    }
    await vi.waitFor(() => {
      if (second.remoteDescription === null) {
        throw new Error("waiting for video answer");
      }
    });
    second.openAll();
    await video;
    expect(second.addedTransceivers).toEqual([
      { kind: "video", direction: "recvonly" },
    ]);
    expect(pc.closed).toBe(true);
    connection.close();
  } finally {
    server.stop();
    vi.unstubAllGlobals();
  }
});

test("the video track serves later views and goes away with the connection", async () => {
  const { connect } = await loadClient();
  const { onScreenVideo } = await import("../../src/client/connection.ts");
  const { server } = await setupHost(["link"]);
  try {
    const connection = await connect({ url, token: "tok" });
    await openFirstLink(connection);
    const video = connection.enableScreenVideo?.();
    await vi.waitFor(() => {
      if (!FakePeerConnection.instances[1]?.remoteDescription) {
        throw new Error("waiting for the video peer");
      }
    });
    const pc = FakePeerConnection.instances[1];
    pc?.openAll();
    await video;
    const stream = { id: "screen" } as unknown as MediaStream;
    pc?.ontrack?.({ track: { kind: "video" }, streams: [stream] });

    // The link has one track and announces it once, so a reopened view must get it too.
    for (let view = 0; view < 2; view += 1) {
      const seen: Array<MediaStream | null> = [];
      onScreenVideo((next) => seen.push(next))();
      expect(seen).toEqual([stream]);
    }

    const open: Array<MediaStream | null> = [];
    onScreenVideo((next) => open.push(next));
    connection.close();
    expect(open).toEqual([stream, null]);
    const late: Array<MediaStream | null> = [];
    onScreenVideo((next) => late.push(next));
    expect(late).toEqual([]);
  } finally {
    server.stop();
    vi.unstubAllGlobals();
  }
});

test("a device call over the WebSocket does not hold up screen video", async () => {
  const { connect } = await loadClient();
  const { server, socket } = await setupHost(["link"]);
  const { setCapEnabled } = await import("../../src/client/device/index.ts");
  const locate = vi.fn();
  vi.stubGlobal("navigator", { geolocation: { getCurrentPosition: locate } });
  setCapEnabled("device.location", true);
  try {
    const connection = await connect({
      url,
      token: "tok",
      screenVideoDrainMs: 25,
    });
    await openFirstLink(connection);
    socket()?.send(
      JSON.stringify({
        t: "device.call",
        call_id: "call_slow",
        cap: "device.location",
        action: "get",
        args: {},
      }),
    );
    // The browser is still looking for the position: the call stays open.
    await vi.waitFor(() => expect(locate).toHaveBeenCalled());
    const video = connection.enableScreenVideo?.();
    video?.catch(() => undefined);
    await vi.waitFor(() => {
      if (!FakePeerConnection.instances[1]?.remoteDescription) {
        throw new Error("waiting for the video peer");
      }
    });
    FakePeerConnection.instances[1]?.openAll();
    await video;
    connection.close();
  } finally {
    setCapEnabled("device.location", false);
    server.stop();
    vi.unstubAllGlobals();
  }
});

test("a new call during a screen-video drain uses the WebSocket", async () => {
  const { connect } = await loadClient();
  const { server, wsRequests } = await setupHost(["link"]);
  try {
    const connection = await connect({ url, token: "tok" });
    const { pc } = await openFirstLink(connection);
    const rpc = pc.channel("rpc");
    const pending = connection.call("system.ping", {
      note: "before",
      op_id: "op_before",
    });
    await vi.waitFor(() => {
      if (rpc.sent.length === 0) {
        throw new Error("waiting for link request");
      }
    });
    const request = frameOf(rpc.sent[0]);
    const video = connection.enableScreenVideo?.();
    const during = connection.call("system.ping", {
      note: "during",
      op_id: "op_during",
    });
    await expect(during).resolves.toEqual({ seq: 7 });
    expect(rpc.sent).toHaveLength(1);
    expect(
      wsRequests.some(
        (frame) =>
          frame.t === "req" &&
          frame.m === "system.ping" &&
          JSON.stringify(frame.p).includes("during"),
      ),
    ).toBe(true);
    expect(pc.closed).toBe(false);
    rpc.onmessage?.({
      data: JSON.stringify({ t: "res", id: request.id, r: { seq: 42 } }),
    });
    await expect(pending).resolves.toEqual({ seq: 42 });
    await vi.waitFor(() => {
      if (FakePeerConnection.instances.length !== 2) {
        throw new Error("waiting for the video peer");
      }
    });
    const second = FakePeerConnection.instances[1];
    if (second === undefined) {
      throw new Error("missing video peer");
    }
    await vi.waitFor(() => {
      if (second.remoteDescription === null) {
        throw new Error("waiting for video answer");
      }
    });
    second.openAll();
    await video;
    connection.close();
  } finally {
    server.stop();
    vi.unstubAllGlobals();
  }
});

test("enableScreenVideo timeout keeps the old link and resumes using it", async () => {
  const { connect } = await loadClient();
  const { server } = await setupHost(["link"]);
  try {
    const connection = await connect({
      url,
      token: "tok",
      screenVideoDrainMs: 25,
    });
    const { pc } = await openFirstLink(connection);
    const rpc = pc.channel("rpc");
    const pending = connection.call("system.ping", {
      note: "stuck",
      op_id: "op_stuck",
    });
    await vi.waitFor(() => {
      if (rpc.sent.length === 0) {
        throw new Error("waiting for link request");
      }
    });
    const stuck = frameOf(rpc.sent[0]);
    const video = connection.enableScreenVideo?.();
    await expect(video).rejects.toThrow(/busy.*try again/i);
    expect(pc.closed).toBe(false);
    expect(rpc.closed).toBe(false);
    expect(FakePeerConnection.instances).toHaveLength(1);
    const after = connection.call("system.ping", {
      note: "after",
      op_id: "op_after",
    });
    await vi.waitFor(() => {
      if (rpc.sent.length !== 2) {
        throw new Error("waiting for the resumed link call");
      }
    });
    const resumed = frameOf(rpc.sent[1]);
    expect(resumed.m).toBe("system.ping");
    rpc.onmessage?.({
      data: JSON.stringify({ t: "res", id: resumed.id, r: { seq: 12 } }),
    });
    await expect(after).resolves.toEqual({ seq: 12 });
    rpc.onmessage?.({
      data: JSON.stringify({ t: "res", id: stuck.id, r: { seq: 11 } }),
    });
    await expect(pending).resolves.toEqual({ seq: 11 });
    const retry = connection.enableScreenVideo?.();
    await vi.waitFor(() => {
      if (FakePeerConnection.instances.length !== 2) {
        throw new Error("waiting for the retried video peer");
      }
    });
    const second = FakePeerConnection.instances[1];
    if (second === undefined) {
      throw new Error("missing video peer");
    }
    await vi.waitFor(() => {
      if (second.remoteDescription === null) {
        throw new Error("waiting for video answer");
      }
    });
    second.openAll();
    await retry;
    connection.close();
  } finally {
    server.stop();
    vi.unstubAllGlobals();
  }
});

test("concurrent enableScreenVideo calls share one switch", async () => {
  const { connect } = await loadClient();
  const { server, wsRequests } = await setupHost(["link"]);
  try {
    const connection = await connect({ url, token: "tok" });
    const { pc } = await openFirstLink(connection);
    const rpc = pc.channel("rpc");
    const pending = connection.call("system.ping", {
      note: "concurrent",
      op_id: "op_concurrent",
    });
    await vi.waitFor(() => {
      if (rpc.sent.length === 0) {
        throw new Error("waiting for link request");
      }
    });
    const request = frameOf(rpc.sent[0]);
    const first = connection.enableScreenVideo?.();
    const second = connection.enableScreenVideo?.();
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(FakePeerConnection.instances).toHaveLength(1);
    rpc.onmessage?.({
      data: JSON.stringify({ t: "res", id: request.id, r: { seq: 43 } }),
    });
    await expect(pending).resolves.toEqual({ seq: 43 });
    await vi.waitFor(() => {
      if (FakePeerConnection.instances.length !== 2) {
        throw new Error("waiting for the video peer");
      }
    });
    const peer = FakePeerConnection.instances[1];
    if (peer === undefined) {
      throw new Error("missing video peer");
    }
    await vi.waitFor(() => {
      if (peer.remoteDescription === null) {
        throw new Error("waiting for video answer");
      }
    });
    peer.openAll();
    await Promise.all([first, second]);
    expect(FakePeerConnection.instances).toHaveLength(2);
    expect(
      wsRequests.filter(
        (frame) => frame.t === "req" && frame.m === "link.offer",
      ),
    ).toHaveLength(2);
    connection.close();
  } finally {
    server.stop();
    vi.unstubAllGlobals();
  }
});

test("closing during a screen-video drain rejects the switch", async () => {
  const { connect } = await loadClient();
  const { server } = await setupHost(["link"]);
  try {
    const connection = await connect({ url, token: "tok" });
    const { pc } = await openFirstLink(connection);
    const rpc = pc.channel("rpc");
    const pending = connection.call("system.ping", {
      note: "closing",
      op_id: "op_closing",
    });
    await vi.waitFor(() => {
      if (rpc.sent.length === 0) {
        throw new Error("waiting for link request");
      }
    });
    const video = connection.enableScreenVideo?.();
    const pendingRejected = expect(pending).rejects.toThrow(/closed/);
    connection.close();
    await expect(video).rejects.toThrow(/closed/);
    await pendingRejected;
    expect(FakePeerConnection.instances).toHaveLength(1);
  } finally {
    server.stop();
    vi.unstubAllGlobals();
  }
});

test("a disconnect during a screen-video drain rejects the switch", async () => {
  const { connect } = await loadClient();
  const { server, socket } = await setupHost(["link"]);
  try {
    const connection = await connect({ url, token: "tok" });
    const { pc } = await openFirstLink(connection);
    const rpc = pc.channel("rpc");
    const pending = connection.call("system.ping", {
      note: "disconnect",
      op_id: "op_disconnect",
    });
    await vi.waitFor(() => {
      if (rpc.sent.length === 0) {
        throw new Error("waiting for link request");
      }
    });
    const video = connection.enableScreenVideo?.();
    const pendingRejected = expect(pending).rejects.toThrow();
    socket()?.close();
    await expect(video).rejects.toThrow(
      /connection closed|not connected|closed/i,
    );
    await pendingRejected;
    expect(FakePeerConnection.instances).toHaveLength(1);
    connection.close();
  } finally {
    server.stop();
    vi.unstubAllGlobals();
  }
});

test("events are neither lost nor repeated across a screen-video switch", async () => {
  const { connect } = await loadClient();
  const { server, socket } = await setupHost(["link"]);
  try {
    const connection = await connect({ url, token: "tok" });
    const { pc, events } = await openFirstLink(connection);
    const rpc = pc.channel("rpc");
    const oldEvents = pc.channel("events");
    const ws = socket();
    const sendWs = (seq: number) => {
      ws?.send(
        JSON.stringify({ t: "evt", s: seq, k: "system.ping", d: { seq } }),
      );
    };
    const sendLink = (channel: FakeChannel, seq: number) => {
      channel.onmessage?.({
        data: JSON.stringify({
          t: "evt",
          s: seq,
          k: "system.ping",
          d: { seq },
        }),
      });
    };
    sendWs(1);
    sendLink(oldEvents, 1);
    await vi.waitFor(() => {
      if (!events.some((event) => event.k === "system.ping")) {
        throw new Error("waiting for event 1");
      }
    });
    const pending = connection.call("system.ping", {
      note: "events",
      op_id: "op_events",
    });
    await vi.waitFor(() => {
      if (rpc.sent.length === 0) {
        throw new Error("waiting for link request");
      }
    });
    const request = frameOf(rpc.sent[0]);
    const video = connection.enableScreenVideo?.();
    sendLink(oldEvents, 2);
    sendWs(2);
    await vi.waitFor(() => {
      if (!events.some((event) => event.k === "system.ping" && event.s === 2)) {
        throw new Error("waiting for event 2 during drain");
      }
    });
    rpc.onmessage?.({
      data: JSON.stringify({ t: "res", id: request.id, r: { seq: 44 } }),
    });
    await expect(pending).resolves.toEqual({ seq: 44 });
    await vi.waitFor(() => {
      if (FakePeerConnection.instances.length !== 2) {
        throw new Error("waiting for the video peer");
      }
    });
    const second = FakePeerConnection.instances[1];
    if (second === undefined) {
      throw new Error("missing video peer");
    }
    await vi.waitFor(() => {
      if (second.remoteDescription === null) {
        throw new Error("waiting for video answer");
      }
    });
    second.openAll();
    await video;
    const newEvents = second.channel("events");
    sendWs(3);
    sendLink(newEvents, 3);
    await vi.waitFor(() => {
      if (!events.some((event) => event.k === "system.ping" && event.s === 3)) {
        throw new Error("waiting for event 3 after switch");
      }
    });
    const seqs = events
      .filter((event) => event.k === "system.ping")
      .map((event) => event.s);
    expect(seqs).toEqual([1, 2, 3]);
    connection.close();
  } finally {
    server.stop();
    vi.unstubAllGlobals();
  }
});

test("edge transport refuses welcome before a verified challenge", async () => {
  const { EdgeWebRtcTransport } = await import(
    "../../src/client/transports/webrtc.ts"
  );
  const { newDeviceKey, newHostKey } = await import("../support/direct.ts");
  const device = await newDeviceKey();
  const host = await newHostKey();
  vi.stubGlobal("RTCPeerConnection", FakePeerConnection);
  FakePeerConnection.instances = [];
  let opened = false;
  const fallbacks: string[] = [];
  const transport = new EdgeWebRtcTransport({
    edgeUrl: "https://edge.example",
    hostId: "host_mac",
    deviceId: "dev_edge",
    deviceKey: device.pair.privateKey,
    hostPubkey: host.pubkey,
    onFrame: () => undefined,
    onOpen: () => {
      opened = true;
    },
    onFallback: (reason) => fallbacks.push(reason),
    PeerConnection: FakePeerConnection as unknown as typeof RTCPeerConnection,
  });
  const pc = FakePeerConnection.instances[0];
  const rpc = pc.channel("rpc");
  rpc.open();
  rpc.onmessage?.({
    data: JSON.stringify({
      t: "welcome",
      proto: 1,
      host_seq: 0,
      caps: [],
    }),
  });
  expect(opened).toBe(false);
  expect(fallbacks).toEqual(["identity_changed"]);
  transport.close();
  vi.unstubAllGlobals();
});

test("edge transport negotiates screen video and delivers the remote track", async () => {
  const { EdgeWebRtcTransport } = await import(
    "../../src/client/transports/webrtc.ts"
  );
  const { newDeviceKey, newHostKey } = await import("../support/direct.ts");
  const device = await newDeviceKey();
  const host = await newHostKey();
  vi.stubGlobal("RTCPeerConnection", FakePeerConnection);
  FakePeerConnection.instances = [];
  const tracks: MediaStream[] = [];
  const transport = new EdgeWebRtcTransport({
    edgeUrl: "https://edge.example",
    hostId: "host_mac",
    deviceId: "dev_edge",
    deviceKey: device.pair.privateKey,
    hostPubkey: host.pubkey,
    withVideo: true,
    onFrame: () => undefined,
    onVideoTrack: (stream) => tracks.push(stream),
    onOpen: () => undefined,
    onFallback: () => undefined,
    PeerConnection: FakePeerConnection as unknown as typeof RTCPeerConnection,
  });
  const pc = FakePeerConnection.instances[0];
  expect(pc.addedTransceivers).toEqual([
    { kind: "video", direction: "recvonly" },
  ]);
  const stream = { id: "edge-video" } as unknown as MediaStream;
  pc.ontrack?.({ track: { kind: "video" }, streams: [stream] });
  expect(tracks).toEqual([stream]);
  transport.close();
  vi.unstubAllGlobals();
});

test("edge transport routes in-band stream channels to onBinary", async () => {
  const { EdgeWebRtcTransport } = await import(
    "../../src/client/transports/webrtc.ts"
  );
  const { newDeviceKey, newHostKey } = await import("../support/direct.ts");
  const device = await newDeviceKey();
  const host = await newHostKey();
  vi.stubGlobal("RTCPeerConnection", FakePeerConnection);
  FakePeerConnection.instances = [];
  const chunks: ArrayBuffer[] = [];
  const transport = new EdgeWebRtcTransport({
    edgeUrl: "https://edge.example",
    hostId: "host_mac",
    deviceId: "dev_edge",
    deviceKey: device.pair.privateKey,
    hostPubkey: host.pubkey,
    onFrame: () => undefined,
    onBinary: (data) => chunks.push(data),
    onOpen: () => undefined,
    onFallback: () => undefined,
    PeerConnection: FakePeerConnection as unknown as typeof RTCPeerConnection,
  });
  const pc = FakePeerConnection.instances[0];
  expect(pc.ondatachannel).not.toBeNull();
  const dynamic = new FakeChannel("stream:edge", undefined);
  pc.ondatachannel?.({ channel: dynamic });
  expect(dynamic.binaryType).toBe("arraybuffer");
  const bytes = new Uint8Array([9, 8, 7]);
  dynamic.onmessage?.({ data: bytes.buffer });
  expect(chunks).toHaveLength(1);
  expect(new Uint8Array(chunks[0])).toEqual(bytes);
  const finished = new FakeChannel("stream:done", undefined);
  pc.ondatachannel?.({ channel: finished });
  finished.onclose?.({});
  transport.close();
  expect(dynamic.closed).toBe(true);
  expect(finished.closed).toBe(false);
  vi.unstubAllGlobals();
});

test("edge transport maps peer retry to retryable turn_failed and reject to unauthorized", async () => {
  const { EdgeWebRtcTransport } = await import(
    "../../src/client/transports/webrtc.ts"
  );
  const { newDeviceKey, newHostKey } = await import("../support/direct.ts");
  const device = await newDeviceKey();
  const host = await newHostKey();
  vi.stubGlobal("RTCPeerConnection", FakePeerConnection);
  for (const [frame, expected] of [
    [{ t: "peer.retry" }, "peer_retry"],
    [{ t: "peer.rejected" }, "unauthorized"],
  ] as const) {
    FakePeerConnection.instances = [];
    FakeEdgeSocket.instances = [];
    const fallbacks: string[] = [];
    const transport = new EdgeWebRtcTransport({
      edgeUrl: "https://edge.example",
      hostId: "host_mac",
      deviceId: "dev_edge",
      deviceKey: device.pair.privateKey,
      hostPubkey: host.pubkey,
      onFrame: () => undefined,
      onOpen: () => undefined,
      onFallback: (reason) => fallbacks.push(reason),
      PeerConnection: FakePeerConnection as unknown as typeof RTCPeerConnection,
      WebSocketImpl: FakeEdgeSocket as unknown as typeof WebSocket,
    });
    await transport.start();
    const socket = FakeEdgeSocket.instances[0];
    if (socket === undefined) {
      throw new Error("edge transport did not open socket");
    }
    socket.message(frame);
    await vi.waitFor(() => {
      if (fallbacks.length === 0) {
        throw new Error("waiting for edge fallback");
      }
    });
    expect(fallbacks).toEqual([expected]);
    transport.close();
  }
  vi.unstubAllGlobals();
});

test("edge WebRTC failures show the documented diagnosis and keep retrying", async () => {
  const { openConnection } = await import("../../src/client/connection.ts");
  const { newDeviceKey, newHostKey } = await import("../support/direct.ts");
  const device = await newDeviceKey();
  const host = await newHostKey();
  const statuses: string[] = [];
  vi.stubGlobal("RTCPeerConnection", FakePeerConnection);
  vi.stubGlobal("WebSocket", FakeEdgeSocket as unknown as typeof WebSocket);
  vi.stubGlobal(
    "fetch",
    async () =>
      new Response(JSON.stringify({ error: "turn_unavailable" }), {
        status: 503,
        headers: { "content-type": "application/json" },
      }),
  );
  FakePeerConnection.instances = [];
  FakeEdgeSocket.instances = [];
  const { connection } = openConnection({
    url: "https://edge.example",
    device: {
      id: "dev_edge",
      key: device.pair.privateKey,
      hostPubkey: host.pubkey,
      hostFp: host.fp,
    },
    edge: { edgeUrl: "https://edge.example", hostId: "host_edge" },
    onStatus: (status) => statuses.push(status),
  });
  try {
    await vi.waitFor(() => {
      if (FakeEdgeSocket.instances.length === 0) {
        throw new Error("waiting for edge socket");
      }
    });
    expect(FakeEdgeSocket.instances).toHaveLength(1);
    FakeEdgeSocket.instances[0]?.open();
    FakeEdgeSocket.instances[0]?.message({ t: "peer.accepted" });
    await vi.waitFor(() => {
      if (!statuses.includes("edge_unreachable")) {
        throw new Error("waiting for edge_unreachable");
      }
    });
    await vi.waitFor(() => {
      if (FakeEdgeSocket.instances.length < 2) {
        throw new Error("waiting for background retry");
      }
    });
    expect(statuses.at(-1)).toBe("edge_unreachable");
  } finally {
    connection.close();
    vi.unstubAllGlobals();
  }
});

test("403 unknown_peer from TURN fetch retries instead of halting as unauthorized", async () => {
  const { openConnection } = await import("../../src/client/connection.ts");
  const { newDeviceKey, newHostKey } = await import("../support/direct.ts");
  const device = await newDeviceKey();
  const host = await newHostKey();
  const statuses: string[] = [];
  vi.stubGlobal("RTCPeerConnection", FakePeerConnection);
  vi.stubGlobal("WebSocket", FakeEdgeSocket as unknown as typeof WebSocket);
  vi.stubGlobal(
    "fetch",
    async () =>
      new Response(JSON.stringify({ error: "unknown_peer" }), {
        status: 403,
        headers: { "content-type": "application/json" },
      }),
  );
  FakePeerConnection.instances = [];
  FakeEdgeSocket.instances = [];
  const { connection } = openConnection({
    url: "https://edge.example",
    device: {
      id: "dev_edge",
      key: device.pair.privateKey,
      hostPubkey: host.pubkey,
      hostFp: host.fp,
    },
    edge: { edgeUrl: "https://edge.example", hostId: "host_edge" },
    onStatus: (status) => statuses.push(status),
  });
  try {
    await vi.waitFor(() => {
      if (FakeEdgeSocket.instances.length === 0) {
        throw new Error("waiting for edge socket");
      }
    });
    FakeEdgeSocket.instances[0]?.open();
    FakeEdgeSocket.instances[0]?.message({ t: "peer.accepted" });
    await vi.waitFor(() => {
      if (!statuses.includes("reconnecting")) {
        throw new Error("waiting for retrying connection");
      }
    });
    expect(statuses).not.toContain("unauthorized");
    expect(statuses).not.toContain("edge_unreachable");
    await vi.waitFor(() => {
      if (FakeEdgeSocket.instances.length < 2) {
        throw new Error("waiting for retry after unknown_peer");
      }
    });
  } finally {
    connection.close();
    vi.unstubAllGlobals();
  }
});

test("host peer.retry keeps ordinary reconnecting state and retries", async () => {
  const { openConnection } = await import("../../src/client/connection.ts");
  const { newDeviceKey, newHostKey } = await import("../support/direct.ts");
  const device = await newDeviceKey();
  const host = await newHostKey();
  const statuses: string[] = [];
  vi.stubGlobal("RTCPeerConnection", FakePeerConnection);
  vi.stubGlobal("WebSocket", FakeEdgeSocket as unknown as typeof WebSocket);
  FakePeerConnection.instances = [];
  FakeEdgeSocket.instances = [];
  const { connection } = openConnection({
    url: "https://edge.example",
    device: {
      id: "dev_edge",
      key: device.pair.privateKey,
      hostPubkey: host.pubkey,
      hostFp: host.fp,
    },
    edge: { edgeUrl: "https://edge.example", hostId: "host_edge" },
    onStatus: (status) => statuses.push(status),
  });
  try {
    await vi.waitFor(() => {
      if (FakeEdgeSocket.instances.length === 0) {
        throw new Error("waiting for edge socket");
      }
    });
    FakeEdgeSocket.instances[0]?.open();
    FakeEdgeSocket.instances[0]?.message({ t: "peer.retry" });
    await vi.waitFor(() => {
      if (!statuses.includes("reconnecting")) {
        throw new Error("waiting for reconnecting");
      }
    });
    expect(statuses).not.toContain("edge_unreachable");
    await vi.waitFor(() => {
      if (FakeEdgeSocket.instances.length < 2) {
        throw new Error("waiting for background retry");
      }
    });
    expect(statuses.at(-1)).toBe("reconnecting");
  } finally {
    connection.close();
    vi.unstubAllGlobals();
  }
});

test("edge_closed and offline edge failures do not claim the network blocks WebRTC", async () => {
  const { openConnection } = await import("../../src/client/connection.ts");
  const { problemText } = await import("../../src/app/hosts/useHosts.ts");
  const { newDeviceKey, newHostKey } = await import("../support/direct.ts");
  const device = await newDeviceKey();
  const host = await newHostKey();
  const statuses: string[] = [];
  vi.stubGlobal("RTCPeerConnection", FakePeerConnection);
  vi.stubGlobal("WebSocket", FakeEdgeSocket as unknown as typeof WebSocket);
  FakePeerConnection.instances = [];
  FakeEdgeSocket.instances = [];
  const { connection } = openConnection({
    url: "https://edge.example",
    device: {
      id: "dev_edge",
      key: device.pair.privateKey,
      hostPubkey: host.pubkey,
      hostFp: host.fp,
    },
    edge: { edgeUrl: "https://edge.example", hostId: "host_edge" },
    onStatus: (status) => statuses.push(status),
  });
  try {
    await vi.waitFor(() => {
      const socket = FakeEdgeSocket.instances[0];
      if (socket === undefined) {
        throw new Error("waiting for edge socket");
      }
      socket.emit("close", {});
    });
    expect(statuses.at(-1)).toBe("reconnecting");
    expect(statuses).not.toContain("edge_unreachable");
    expect(problemText("reconnecting", null)).toBeUndefined();
    expect(problemText("connected", null)).toBeUndefined();
    expect(problemText("edge_unreachable", null)).toBe(
      "Cannot reach host (network blocks WebRTC)",
    );
  } finally {
    connection.close();
    vi.unstubAllGlobals();
  }
});

test("a dual-URL edge profile tries direct first and falls back to the edge", async () => {
  const { openConnection } = await import("../../src/client/connection.ts");
  const { newDeviceKey, newHostKey } = await import("../support/direct.ts");
  const device = await newDeviceKey();
  const host = await newHostKey();
  const statuses: string[] = [];
  vi.stubGlobal("RTCPeerConnection", FakePeerConnection);
  vi.stubGlobal("WebSocket", FakeEdgeSocket as unknown as typeof WebSocket);
  FakePeerConnection.instances = [];
  FakeEdgeSocket.instances = [];
  const { connection } = openConnection({
    url: "wss://mac.tailnet.ts.net/ws",
    device: {
      id: "dev_edge",
      key: device.pair.privateKey,
      hostPubkey: host.pubkey,
      hostFp: host.fp,
    },
    edge: { edgeUrl: "https://edge.example", hostId: "host_edge" },
    preferDirect: true,
    onStatus: (status) => statuses.push(status),
  });
  try {
    await vi.waitFor(() => {
      if (FakeEdgeSocket.instances.length === 0) {
        throw new Error("waiting for direct socket");
      }
    });
    expect(FakeEdgeSocket.instances[0]?.url).toBe(
      "wss://mac.tailnet.ts.net/ws",
    );
    FakeEdgeSocket.instances[0]?.emit("close", { code: 1006, reason: "" });
    await vi.waitFor(
      () => {
        if (FakeEdgeSocket.instances.length < 2) {
          throw new Error("waiting for edge fallback");
        }
      },
      { timeout: 3000 },
    );
    expect(FakeEdgeSocket.instances[1]?.url).toContain(
      "wss://edge.example/v1/peer/host_edge",
    );
    expect(statuses).toContain("reconnecting");
  } finally {
    connection.close();
    vi.unstubAllGlobals();
  }
});

test("a synchronous direct dial failure still handles the edge fallback as edge", async () => {
  const { openConnection } = await import("../../src/client/connection.ts");
  const { newDeviceKey, newHostKey } = await import("../support/direct.ts");
  const device = await newDeviceKey();
  const host = await newHostKey();
  const statuses: string[] = [];
  class ThrowingDirectSocket extends FakeEdgeSocket {
    constructor(url: string) {
      if (url === "wss://mac.tailnet.ts.net/ws") {
        throw new Error("direct blocked");
      }
      super(url);
    }
  }
  vi.stubGlobal("RTCPeerConnection", FakePeerConnection);
  vi.stubGlobal(
    "WebSocket",
    ThrowingDirectSocket as unknown as typeof WebSocket,
  );
  vi.stubGlobal(
    "fetch",
    async () =>
      new Response(JSON.stringify({ error: "turn_unavailable" }), {
        status: 503,
        headers: { "content-type": "application/json" },
      }),
  );
  FakePeerConnection.instances = [];
  FakeEdgeSocket.instances = [];
  const { connection } = openConnection({
    url: "wss://mac.tailnet.ts.net/ws",
    device: {
      id: "dev_edge",
      key: device.pair.privateKey,
      hostPubkey: host.pubkey,
      hostFp: host.fp,
    },
    edge: { edgeUrl: "https://edge.example", hostId: "host_edge" },
    preferDirect: true,
    onStatus: (status) => statuses.push(status),
  });
  try {
    await vi.waitFor(() => {
      if (FakeEdgeSocket.instances.length === 0) {
        throw new Error("waiting for edge peer socket");
      }
    });
    const edgeSocket = FakeEdgeSocket.instances[0];
    expect(edgeSocket?.url).toContain("wss://edge.example/v1/peer/host_edge");
    edgeSocket?.open();
    edgeSocket?.message({ t: "peer.accepted" });
    await vi.waitFor(() => {
      if (!statuses.includes("edge_unreachable")) {
        throw new Error("waiting for edge failure mapping");
      }
    });
  } finally {
    connection.close();
    vi.unstubAllGlobals();
  }
});

test("edge transport maps a 4003 revoked close to an immediate revocation", async () => {
  const { openConnection } = await import("../../src/client/connection.ts");
  const { newDeviceKey, newHostKey } = await import("../support/direct.ts");
  const device = await newDeviceKey();
  const host = await newHostKey();
  const statuses: string[] = [];
  vi.stubGlobal("RTCPeerConnection", FakePeerConnection);
  vi.stubGlobal("WebSocket", FakeEdgeSocket as unknown as typeof WebSocket);
  FakePeerConnection.instances = [];
  FakeEdgeSocket.instances = [];
  const { connection } = openConnection({
    url: "https://edge.example",
    device: {
      id: "dev_edge",
      key: device.pair.privateKey,
      hostPubkey: host.pubkey,
      hostFp: host.fp,
    },
    edge: { edgeUrl: "https://edge.example", hostId: "host_edge" },
    onStatus: (status) => statuses.push(status),
  });
  try {
    await vi.waitFor(() => {
      if (FakeEdgeSocket.instances.length === 0) {
        throw new Error("waiting for edge socket");
      }
    });
    FakeEdgeSocket.instances[0]?.emit("close", {
      code: 4003,
      reason: "revoked",
    });
    await vi.waitFor(() => {
      if (!statuses.includes("unauthorized")) {
        throw new Error("waiting for unauthorized");
      }
    });
    expect(statuses).not.toContain("reconnecting");
    expect(FakeEdgeSocket.instances).toHaveLength(1);
  } finally {
    connection.close();
    vi.unstubAllGlobals();
  }
});

test("edge transport carries voice stream chunks on the ordered rpc channel", async () => {
  const { EdgeWebRtcTransport } = await import(
    "../../src/client/transports/webrtc.ts"
  );
  const { newDeviceKey, newHostKey } = await import("../support/direct.ts");
  const device = await newDeviceKey();
  const host = await newHostKey();
  vi.stubGlobal("RTCPeerConnection", FakePeerConnection);
  FakePeerConnection.instances = [];
  const received: ArrayBuffer[] = [];
  const transport = new EdgeWebRtcTransport({
    edgeUrl: "https://edge.example",
    hostId: "host_edge",
    deviceId: "dev_edge",
    deviceKey: device.pair.privateKey,
    hostPubkey: host.pubkey,
    onFrame: () => undefined,
    onBinary: (data) => received.push(data),
    onOpen: () => undefined,
    onFallback: () => undefined,
    PeerConnection: FakePeerConnection as unknown as typeof RTCPeerConnection,
  });
  const pc = FakePeerConnection.instances[0];
  const rpc = pc.channel("rpc");
  const files = pc.channel("files");
  rpc.open();
  (transport as unknown as { opened: boolean }).opened = true;
  const chunk = new Uint8Array([0x10, 1, 2, 3]).buffer;
  expect(transport.sendBinary(chunk)).toBe(true);
  expect(rpc.sent).toHaveLength(1);
  expect(files.sent).toHaveLength(0);
  rpc.onmessage?.({ data: new Uint8Array([0x10, 4, 5]).buffer });
  expect(received).toHaveLength(1);
  expect(new Uint8Array(received[0] ?? new ArrayBuffer(0))).toEqual(
    new Uint8Array([0x10, 4, 5]),
  );
  transport.close();
  vi.unstubAllGlobals();
});

test("edge transport buffers rpc and events frames until welcome", async () => {
  const { EdgeWebRtcTransport } = await import(
    "../../src/client/transports/webrtc.ts"
  );
  const { newDeviceKey, newHostKey } = await import("../support/direct.ts");
  const device = await newDeviceKey();
  const host = await newHostKey();
  vi.stubGlobal("RTCPeerConnection", FakePeerConnection);
  FakePeerConnection.instances = [];
  const frames: Array<{ channel: string; text: string }> = [];
  let opened = 0;
  const transport = new EdgeWebRtcTransport({
    edgeUrl: "https://edge.example",
    hostId: "host_edge",
    deviceId: "dev_edge",
    deviceKey: device.pair.privateKey,
    hostPubkey: host.pubkey,
    onFrame: (channel, text) => frames.push({ channel, text }),
    onOpen: () => {
      opened += 1;
    },
    onFallback: () => undefined,
    PeerConnection: FakePeerConnection as unknown as typeof RTCPeerConnection,
  });
  const pc = FakePeerConnection.instances[0];
  const rpc = pc.channel("rpc");
  const events = pc.channel("events");
  (transport as unknown as { challengeVerified: boolean }).challengeVerified =
    true;
  const earlyTick = JSON.stringify({ t: "tick", k: "x", d: {} });
  const earlyCall = JSON.stringify({ t: "device.call", call_id: "call_early" });
  events.onmessage?.({ data: earlyTick });
  rpc.onmessage?.({ data: earlyCall });
  expect(frames).toEqual([]);
  expect(opened).toBe(0);
  const welcomeFrame = JSON.stringify({
    t: "welcome",
    proto: 1,
    host_seq: 0,
    caps: [],
  });
  rpc.onmessage?.({ data: welcomeFrame });
  expect(opened).toBe(1);
  expect(frames).toEqual([
    { channel: "rpc", text: welcomeFrame },
    { channel: "events", text: earlyTick },
    { channel: "rpc", text: earlyCall },
  ]);
  events.onmessage?.({ data: JSON.stringify({ t: "tick", k: "y", d: {} }) });
  expect(frames).toHaveLength(4);
  expect(frames[3]?.channel).toBe("events");
  transport.close();
  vi.unstubAllGlobals();
});

test("edge transport fails when a fixed channel closes before or after open", async () => {
  const { EdgeWebRtcTransport } = await import(
    "../../src/client/transports/webrtc.ts"
  );
  const { newDeviceKey, newHostKey } = await import("../support/direct.ts");
  const device = await newDeviceKey();
  const host = await newHostKey();
  vi.stubGlobal("RTCPeerConnection", FakePeerConnection);
  for (const opened of [false, true]) {
    FakePeerConnection.instances = [];
    const fallbacks: string[] = [];
    const transport = new EdgeWebRtcTransport({
      edgeUrl: "https://edge.example",
      hostId: "host_edge",
      deviceId: "dev_edge",
      deviceKey: device.pair.privateKey,
      hostPubkey: host.pubkey,
      onFrame: () => undefined,
      onOpen: () => undefined,
      onFallback: (reason) => fallbacks.push(reason),
      PeerConnection: FakePeerConnection as unknown as typeof RTCPeerConnection,
    });
    const pc = FakePeerConnection.instances[0];
    pc.channel("rpc").open();
    pc.channel("events").open();
    if (opened) {
      (transport as unknown as { opened: boolean }).opened = true;
    }
    pc.channel("files").onclose?.({});
    expect(fallbacks).toEqual([opened ? "connection_lost" : "channel_closed"]);
    transport.close();
  }
  vi.unstubAllGlobals();
});

test("edge transport surfaces keyring_locked while signing the peer hello", async () => {
  const { openConnection } = await import("../../src/client/connection.ts");
  const { platform } = await import("../../src/client/platform.ts");
  const { KeyringLocked } = await import("../../src/client/errors.ts");
  const { newDeviceKey, newHostKey } = await import("../support/direct.ts");
  const device = await newDeviceKey();
  const host = await newHostKey();
  const statuses: string[] = [];
  const sign = vi
    .spyOn(platform().keys, "sign")
    .mockRejectedValue(new KeyringLocked());
  vi.stubGlobal("RTCPeerConnection", FakePeerConnection);
  vi.stubGlobal("WebSocket", FakeEdgeSocket as unknown as typeof WebSocket);
  FakePeerConnection.instances = [];
  FakeEdgeSocket.instances = [];
  const { connection } = openConnection({
    url: "https://edge.example",
    device: {
      id: "dev_edge",
      key: device.pair.privateKey,
      hostPubkey: host.pubkey,
      hostFp: host.fp,
    },
    edge: { edgeUrl: "https://edge.example", hostId: "host_edge" },
    onStatus: (status) => statuses.push(status),
  });
  try {
    await vi.waitFor(() => {
      if (FakeEdgeSocket.instances.length === 0) {
        throw new Error("waiting for edge socket");
      }
    });
    FakeEdgeSocket.instances[0]?.open();
    await vi.waitFor(() => {
      if (!statuses.includes("keyring_locked")) {
        throw new Error("waiting for keyring_locked");
      }
    });
    expect(statuses).not.toContain("unauthorized");
    await vi.waitFor(
      () => {
        if (FakeEdgeSocket.instances.length < 2) {
          throw new Error("waiting for keyring retry");
        }
      },
      { timeout: 3000 },
    );
  } finally {
    connection.close();
    sign.mockRestore();
    vi.unstubAllGlobals();
  }
});

test("edge transport surfaces keyring errors while answering the DTLS challenge", async () => {
  const { EdgeWebRtcTransport } = await import(
    "../../src/client/transports/webrtc.ts"
  );
  const { platform } = await import("../../src/client/platform.ts");
  const { KeyringLocked } = await import("../../src/client/errors.ts");
  const { dtlsChallengeMessage } = await import(
    "../../src/client/handshake.ts"
  );
  const { b64u, newDeviceKey, newHostKey } = await import(
    "../support/direct.ts"
  );
  const device = await newDeviceKey();
  const host = await newHostKey();
  const localFp = "aa".repeat(32);
  const remoteFp = "bb".repeat(32);
  class StatsPeerConnection extends FakePeerConnection {
    async getStats(): Promise<Map<string, Record<string, unknown>>> {
      return new Map([
        [
          "transport",
          {
            type: "transport",
            dtlsLocalCertificateId: "local",
            dtlsRemoteCertificateId: "remote",
          },
        ],
        ["local", { type: "certificate", fingerprint: localFp }],
        ["remote", { type: "certificate", fingerprint: remoteFp }],
      ]);
    }
  }
  const nonce = b64u(new Uint8Array(32).fill(7));
  const message = await dtlsChallengeMessage(nonce, localFp, remoteFp);
  const sig = new Uint8Array(
    await crypto.subtle.sign(
      { name: "Ed25519" },
      host.pair.privateKey,
      message,
    ),
  );
  const sign = vi
    .spyOn(platform().keys, "sign")
    .mockRejectedValue(new KeyringLocked());
  FakePeerConnection.instances = [];
  const fallbacks: string[] = [];
  const transport = new EdgeWebRtcTransport({
    edgeUrl: "https://edge.example",
    hostId: "host_edge",
    deviceId: "dev_edge",
    deviceKey: device.pair.privateKey,
    hostPubkey: host.pubkey,
    onFrame: () => undefined,
    onOpen: () => undefined,
    onFallback: (reason) => fallbacks.push(reason),
    PeerConnection: StatsPeerConnection as unknown as typeof RTCPeerConnection,
  });
  try {
    const rpc = FakePeerConnection.instances[0].channel("rpc");
    rpc.onmessage?.({
      data: JSON.stringify({
        t: "challenge",
        host: "host_edge",
        nonce,
        host_sig: b64u(sig),
      }),
    });
    await vi.waitFor(() => {
      if (fallbacks.length === 0) {
        throw new Error("waiting for keyring fallback");
      }
    });
    expect(fallbacks).toEqual(["keyring_locked"]);
  } finally {
    transport.close();
    sign.mockRestore();
    vi.unstubAllGlobals();
  }
});

test("edge transport keeps Cloudflare Realtime TURN URLs and opaque username", async () => {
  const { EdgeWebRtcTransport } = await import(
    "../../src/client/transports/webrtc.ts"
  );
  const { newDeviceKey, newHostKey } = await import("../support/direct.ts");
  const device = await newDeviceKey();
  const host = await newHostKey();
  vi.stubGlobal("RTCPeerConnection", FakePeerConnection);
  FakePeerConnection.instances = [];
  class CapturingPC extends FakePeerConnection {
    config: RTCConfiguration | null = null;
    override setConfiguration(config: RTCConfiguration) {
      this.config = config;
    }
  }
  const urls = [
    "turn:turn.cloudflare.com:3478?transport=udp",
    "turn:turn.cloudflare.com:3478?transport=tcp",
    "turns:turn.cloudflare.com:5349?transport=tcp",
    "turn:turn.cloudflare.com:443?transport=udp",
    "turn:turn.cloudflare.com:80?transport=tcp",
    "turns:turn.cloudflare.com:443?transport=tcp",
  ];
  const username =
    "g26b1074e1.ASucXudeOkXwNPKp1ohmEDV8jAieB4b3c6m3t9dVTP8OUepixHMob9HYdQfAFRCKi9CClG4";
  const transport = new EdgeWebRtcTransport({
    edgeUrl: "https://edge.example",
    hostId: "host_edge",
    deviceId: "dev_edge",
    deviceKey: device.pair.privateKey,
    hostPubkey: host.pubkey,
    onFrame: () => undefined,
    onOpen: () => undefined,
    onFallback: () => undefined,
    PeerConnection: CapturingPC as unknown as typeof RTCPeerConnection,
    fetchImpl: (async () =>
      new Response(
        JSON.stringify({
          urls,
          username,
          credential: "credential",
          ttl: 3600,
        }),
        { status: 200, headers: { "content-type": "application/json" } },
      )) as unknown as typeof fetch,
  });
  const pc = FakePeerConnection.instances[0] as CapturingPC;
  (transport as unknown as { accepted: boolean }).accepted = true;
  await (
    transport as unknown as { startOffer: () => Promise<void> }
  ).startOffer();
  transport.close();
  expect(pc.config?.iceServers).toEqual([
    { urls, username, credential: "credential" },
  ]);
  expect(pc.config?.iceTransportPolicy).toBe("relay");
  vi.unstubAllGlobals();
});
