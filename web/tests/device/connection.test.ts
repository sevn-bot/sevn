/**
 * The connection carries device capabilities (plan 0085 D2, D4).
 *
 * Pinned: `hello.caps` carries `agui_events` plus `advertisedCaps()`; a caps change after
 * `welcome` sends `{ t: "device.caps", caps }`; every `device.call` frame is answered with the
 * `device.result` frame `handleDeviceCall` builds, on the same socket.
 *
 * Upload path (W3.R pin): the connection's default `env.upload(blob, name)` for a call sends
 * the mutating `device.upload` request `{ call_id, name, mime: blob.type, data: <base64>,
 * op_id }` before the `device.result`, and puts the returned `attachment_id` in
 * `attachment_ids`.
 */
import { afterEach, beforeEach, expect, vi } from "vitest";
import { red } from "../support/red.ts";

const url = "ws://127.0.0.1:9877/ws";

type Frame = Record<string, unknown>;

type MockSocket = {
  on: (event: "message", handler: (data: unknown) => void) => void;
  send: (data: string) => void;
};

type MockServer = {
  on: (event: "connection", handler: (socket: MockSocket) => void) => void;
  stop: () => void;
};

type Client = {
  connect: (options: { url: string; token?: string }) => Promise<{
    close: () => void;
  }>;
};

type DeviceModule = {
  setCapEnabled: (cap: string, on: boolean) => void;
};

async function loadAll(): Promise<{
  client: Client;
  device: DeviceModule;
  Server: new (address: string) => MockServer;
  WebSocket: unknown;
}> {
  const clientPath = "../../src/client/index.ts";
  const devicePath = "../../src/client/device/index.ts";
  const mockPath = "mock-socket";
  const client = (await import(clientPath)) as Client;
  const device = (await import(devicePath)) as DeviceModule;
  const mock = (await import(mockPath)) as {
    Server: new (address: string) => MockServer;
    WebSocket: unknown;
  };
  return { client, device, Server: mock.Server, WebSocket: mock.WebSocket };
}

function welcome(): string {
  return JSON.stringify({ t: "welcome", proto: 1, host_seq: 0, caps: [] });
}

beforeEach(() => {
  vi.resetModules();
  localStorage.clear();
});

afterEach(() => {
  vi.unstubAllGlobals();
  localStorage.clear();
});

red("W4")(
  "hello advertises enabled caps and changes are sent as device.caps",
  async () => {
    const { client, device, Server, WebSocket } = await loadAll();
    vi.stubGlobal("WebSocket", WebSocket);
    vi.stubGlobal("navigator", { ...navigator, permissions: undefined });
    device.setCapEnabled("device.files", true);
    const server = new Server(url);
    const inbox: Frame[] = [];
    server.on("connection", (socket) => {
      socket.on("message", (data) => {
        const frame = JSON.parse(String(data)) as Frame;
        inbox.push(frame);
        if (frame.t === "hello") socket.send(welcome());
      });
    });
    try {
      const connection = await client.connect({ url, token: "tok" });
      const hello = inbox.find((frame) => frame.t === "hello");
      expect(hello?.caps).toEqual(
        expect.arrayContaining(["agui_events", "device.files"]),
      );
      expect(hello?.caps).not.toContain("device.camera");

      device.setCapEnabled("device.files", false);
      await vi.waitFor(() => {
        const update = inbox.find((frame) => frame.t === "device.caps");
        if (update === undefined) throw new Error("waiting for device.caps");
        expect(update.caps).toEqual([]);
      });
      connection.close();
    } finally {
      server.stop();
    }
  },
);

red("W4")(
  "a device.call frame is answered with a device.result frame",
  async () => {
    const { client, Server, WebSocket } = await loadAll();
    vi.stubGlobal("WebSocket", WebSocket);
    const server = new Server(url);
    const inbox: Frame[] = [];
    let socket: MockSocket | undefined;
    server.on("connection", (next) => {
      socket = next;
      next.on("message", (data) => {
        const frame = JSON.parse(String(data)) as Frame;
        inbox.push(frame);
        if (frame.t === "hello") next.send(welcome());
      });
    });
    try {
      const connection = await client.connect({ url, token: "tok" });
      socket?.send(
        JSON.stringify({
          t: "device.call",
          call_id: "dcall_wire",
          cap: "device.camera",
          action: "photo",
          args: {},
          bot_id: "bot_fixture",
          turn_id: "turn_fixture",
        }),
      );
      await vi.waitFor(() => {
        const result = inbox.find((frame) => frame.t === "device.result");
        if (result === undefined) throw new Error("waiting for device.result");
        // Camera is off on this device, so the device decides last and refuses.
        expect(result).toMatchObject({
          call_id: "dcall_wire",
          ok: false,
          error: { code: "device_refused", data: { reason: "capability_off" } },
        });
      });
      connection.close();
    } finally {
      server.stop();
    }
  },
);

red("W4")(
  "a picked file is uploaded with device.upload before the device.result",
  async () => {
    const { client, device, Server, WebSocket } = await loadAll();
    vi.stubGlobal("WebSocket", WebSocket);
    Object.defineProperty(document, "visibilityState", {
      configurable: true,
      get: () => "visible",
    });
    device.setCapEnabled("device.files", true);
    const file = new File(["total 12"], "receipt.pdf", {
      type: "application/pdf",
    });
    vi.stubGlobal(
      "showOpenFilePicker",
      vi.fn().mockResolvedValue([{ getFile: vi.fn().mockResolvedValue(file) }]),
    );
    const server = new Server(url);
    const inbox: Frame[] = [];
    let socket: MockSocket | undefined;
    server.on("connection", (next) => {
      socket = next;
      next.on("message", (data) => {
        const frame = JSON.parse(String(data)) as Frame;
        inbox.push(frame);
        if (frame.t === "hello") next.send(welcome());
        if (frame.t === "req" && frame.m === "device.upload") {
          next.send(
            JSON.stringify({
              t: "res",
              id: frame.id,
              r: { attachment_id: "att_up", size: 8 },
            }),
          );
        }
      });
    });
    try {
      const connection = await client.connect({ url, token: "tok" });
      socket?.send(
        JSON.stringify({
          t: "device.call",
          call_id: "dcall_pick",
          cap: "device.files",
          action: "pick",
          args: { prompt: "A receipt" },
          bot_id: "bot_fixture",
          turn_id: "turn_fixture",
        }),
      );
      await vi.waitFor(() => {
        const result = inbox.find((frame) => frame.t === "device.result");
        if (result === undefined) throw new Error("waiting for device.result");
        expect(result).toMatchObject({
          call_id: "dcall_pick",
          ok: true,
          attachment_ids: ["att_up"],
        });
      });
      const uploadIndex = inbox.findIndex(
        (frame) => frame.t === "req" && frame.m === "device.upload",
      );
      const resultIndex = inbox.findIndex(
        (frame) => frame.t === "device.result",
      );
      expect(uploadIndex).toBeGreaterThanOrEqual(0);
      expect(uploadIndex).toBeLessThan(resultIndex);
      const params = inbox[uploadIndex]?.p as Record<string, unknown>;
      expect(params).toMatchObject({
        call_id: "dcall_pick",
        name: "receipt.pdf",
        mime: "application/pdf",
        data: btoa("total 12"),
      });
      expect(typeof params.op_id).toBe("string");
      expect(String(params.op_id).length).toBeGreaterThan(0);
      connection.close();
    } finally {
      server.stop();
    }
  },
);
