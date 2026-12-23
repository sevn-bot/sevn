import { expect, vi } from "vitest";
import { red } from "../support/red.ts";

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
  close: () => void;
};

type Connect = (options: {
  url: string;
  token?: string;
  lastSeq?: number;
  transport?: "auto" | "ws";
  iceTimeoutMs?: number;
}) => Promise<Connection>;

class FakeChannel {
  label: string;
  id: number | undefined;
  readyState = "connecting";
  binaryType = "blob";
  onopen: ((event: unknown) => void) | null = null;
  onmessage: ((event: { data: unknown }) => void) | null = null;
  sent: string[] = [];
  closed = false;
  constructor(label: string, id: number | undefined) {
    this.label = label;
    this.id = id;
  }
  send(data: string): void {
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

type MockSocket = {
  on: (event: "message", handler: (data: unknown) => void) => void;
  send: (data: string) => void;
  close: () => void;
};

type MockServer = {
  on: (event: "connection", handler: (socket: MockSocket) => void) => void;
  stop: () => void;
};

async function loadClient(): Promise<{ connect: Connect }> {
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
  socket: MockSocket;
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
  if (socket === undefined) {
    // wait for connection
    await vi.waitFor(() => {
      if (socket === undefined) throw new Error("waiting for socket");
    });
  }
  return { server, wsRequests, socket: socket as MockSocket };
}

const marked = red("W4");

marked("auto upgrades when caps.link", async () => {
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

marked("falls back to ws after ice timeout", async () => {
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

marked("rpc moves to datachannel after open", async () => {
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
