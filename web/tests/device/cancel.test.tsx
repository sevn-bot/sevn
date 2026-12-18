/**
 * `device.cancel` on the web (plan 0085 D11d, WV finding F4).
 *
 * The host sends `{ t: "device.cancel", call_id }` when it stops waiting for a call. The
 * client drops everything that call has on screen (the in-use banner, the "Choose file"
 * prompt, the notify banner), stops its camera tracks, uploads nothing more and sends no
 * `device.result` for it. Other calls, and an unknown `call_id`, are untouched. A closed
 * socket drops every running call the same way.
 */
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { createElement } from "react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { loadComponent } from "../support/components.ts";

const url = "ws://127.0.0.1:9879/ws";

/** For steps that move 512 KiB or wait for a reconnect, on a loaded machine. */
const slow = { timeout: 10_000 };

type Frame = Record<string, unknown>;

type MockSocket = {
  close: () => void;
  on: (event: "message", handler: (data: unknown) => void) => void;
  send: (data: string) => void;
};

type MockServer = {
  on: (event: "connection", handler: (socket: MockSocket) => void) => void;
  stop: () => void;
};

type Phone = {
  call: (id: string, cap: string, action: string, args?: Frame) => void;
  cancel: (id: string) => void;
  results: (id: string) => Frame[];
  uploads: () => Frame[];
  /** Leave `device.upload` requests unanswered until the returned function is called. */
  holdUploads: () => () => void;
  /** Close the socket from the host side; the client reconnects on its own. */
  drop: () => void;
  connections: () => number;
  /** Resolves once the client has handled every frame sent before it. */
  settled: () => Promise<void>;
};

const open: Array<() => void> = [];

/** A connected web client with `caps` on, the `InUse` surface rendered, and its host. */
async function openPhone(caps: string[]): Promise<Phone> {
  const clientPath = "../../src/client/index.ts";
  const devicePath = "../../src/client/device/index.ts";
  const mockPath = "mock-socket";
  const mock = (await import(mockPath)) as {
    Server: new (address: string) => MockServer;
    WebSocket: unknown;
  };
  vi.stubGlobal("WebSocket", mock.WebSocket);
  const client = (await import(clientPath)) as {
    connect: (options: {
      url: string;
      token?: string;
    }) => Promise<{ close: () => void }>;
  };
  const device = (await import(devicePath)) as {
    setCapEnabled: (cap: string, on: boolean) => void;
  };
  for (const cap of caps) device.setCapEnabled(cap, true);
  const InUse = await loadComponent("../../src/app/device/InUse.tsx", "InUse");
  render(createElement(InUse as never));

  const server = new mock.Server(url);
  const inbox: Frame[] = [];
  let socket: MockSocket | undefined;
  let connections = 0;
  let barriers = 0;
  let held: Array<() => void> | undefined;
  server.on("connection", (next) => {
    socket = next;
    next.on("message", (data) => {
      const frame = JSON.parse(String(data)) as Frame;
      inbox.push(frame);
      if (frame.t === "hello") {
        connections += 1;
        next.send(
          JSON.stringify({ t: "welcome", proto: 1, host_seq: 0, caps: [] }),
        );
      }
      if (frame.t === "req" && frame.m === "device.upload") {
        const { more } = frame.p as { more?: boolean };
        const body = more
          ? { upload_id: "upl_1", size: 4 }
          : { attachment_id: "att_1", size: 4 };
        const reply = () => {
          next.send(JSON.stringify({ t: "res", id: frame.id, r: body }));
        };
        if (held === undefined) reply();
        else held.push(reply);
      }
    });
  });
  const connection = await client.connect({ url, token: "tok" });
  open.push(() => {
    connection.close();
    server.stop();
  });

  function send(frame: Frame): void {
    socket?.send(JSON.stringify(frame));
  }
  function results(id: string): Frame[] {
    return inbox.filter(
      (frame) => frame.t === "device.result" && frame.call_id === id,
    );
  }
  function call(id: string, cap: string, action: string, args = {}): void {
    send({
      t: "device.call",
      call_id: id,
      cap,
      action,
      args,
      bot_id: "bot_fixture",
      turn_id: "turn_fixture",
    });
  }
  return {
    call,
    cancel: (id) => {
      send({ t: "device.cancel", call_id: id });
    },
    results,
    uploads: () =>
      inbox.filter((frame) => frame.t === "req" && frame.m === "device.upload"),
    holdUploads: () => {
      held = [];
      return () => {
        const replies = held ?? [];
        held = undefined;
        for (const reply of replies) reply();
      };
    },
    drop: () => socket?.close(),
    connections: () => connections,
    settled: async () => {
      // The web never offers a shell, so this call is refused at once, after earlier frames.
      barriers += 1;
      const id = `dcall_barrier_${barriers}`;
      call(id, "device.shell", "run", { command: "true" });
      await waitFor(() => expect(results(id)).toHaveLength(1), slow);
      await new Promise((resolve) => setTimeout(resolve, 30));
    },
  };
}

function cameraTrack() {
  const track = { kind: "video", stop: vi.fn() };
  const stream = { getTracks: () => [track], getVideoTracks: () => [track] };
  return { stop: track.stop, stream };
}

/** A MediaRecorder that records until stopped; returns the spy its `start` calls. */
function stubRecorder() {
  const started = vi.fn();
  class Recorder extends EventTarget {
    static isTypeSupported = () => true;
    mimeType = "video/webm";
    state = "inactive";
    start() {
      this.state = "recording";
      started();
    }
    stop() {
      this.state = "inactive";
      const event = new Event("dataavailable");
      Object.defineProperty(event, "data", {
        value: new Blob(["webm"], { type: "video/webm" }),
      });
      this.dispatchEvent(event);
      this.dispatchEvent(new Event("stop"));
    }
  }
  vi.stubGlobal("MediaRecorder", Recorder);
  return started;
}

beforeEach(() => {
  vi.resetModules();
  localStorage.clear();
  Object.defineProperty(document, "visibilityState", {
    configurable: true,
    get: () => "visible",
  });
});

afterEach(() => {
  cleanup();
  for (const close of open.splice(0)) close();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  localStorage.clear();
});

test("a cancel removes the Choose file prompt and the in-use banner", async () => {
  const phone = await openPhone(["device.files"]);
  vi.stubGlobal("navigator", {
    ...navigator,
    userActivation: { isActive: false },
  });
  phone.call("dcall_pick", "device.files", "pick", { prompt: "A receipt" });
  await screen.findByRole("button", { name: "Choose file" });
  expect(screen.getByRole("status").textContent).toMatch(/files/i);

  phone.cancel("dcall_pick");
  await waitFor(() => {
    expect(screen.queryByRole("button", { name: "Choose file" })).toBeNull();
    expect(screen.queryByRole("status")).toBeNull();
  });
  await phone.settled();
  expect(phone.results("dcall_pick")).toEqual([]);
});

test("a cancel removes only its own notify banner", async () => {
  const phone = await openPhone(["device.notify"]);
  vi.stubGlobal("Notification", undefined);
  phone.call("dcall_lunch", "device.notify", "send", {
    title: "Lunch",
    body: "Order now?",
    actions: ["Yes"],
  });
  phone.call("dcall_deploy", "device.notify", "send", {
    title: "Deploy",
    body: "Ship it?",
    actions: ["Ship"],
  });
  await waitFor(() =>
    expect(screen.getAllByRole("alertdialog")).toHaveLength(2),
  );

  phone.cancel("dcall_unknown");
  phone.cancel("dcall_lunch");
  await waitFor(() =>
    expect(screen.getAllByRole("alertdialog")).toHaveLength(1),
  );
  expect(screen.getByRole("alertdialog").textContent).toContain("Deploy");
  fireEvent.click(screen.getByRole("button", { name: "Ship" }));
  await waitFor(() => expect(phone.results("dcall_deploy")).toHaveLength(1));
  expect(phone.results("dcall_deploy")[0]).toMatchObject({
    ok: true,
    data: { action: "Ship" },
  });
  await phone.settled();
  expect(phone.results("dcall_lunch")).toEqual([]);
});

test("a cancel stops a running clip and uploads nothing", async () => {
  const phone = await openPhone(["device.camera"]);
  const { stop, stream } = cameraTrack();
  vi.stubGlobal("navigator", {
    ...navigator,
    mediaDevices: { getUserMedia: vi.fn().mockResolvedValue(stream) },
  });
  const started = stubRecorder();
  phone.call("dcall_clip", "device.camera", "clip", { seconds: 10 });
  await waitFor(() => expect(started).toHaveBeenCalledOnce());
  expect(stop).not.toHaveBeenCalled();

  phone.cancel("dcall_clip");
  await waitFor(() => expect(stop).toHaveBeenCalled());
  await waitFor(() => expect(screen.queryByRole("status")).toBeNull());
  await phone.settled();
  expect(phone.uploads()).toEqual([]);
  expect(phone.results("dcall_clip")).toEqual([]);
});

test("a camera that opens after the cancel is stopped at once", async () => {
  const phone = await openPhone(["device.camera"]);
  const { stop, stream } = cameraTrack();
  let allow: (value: unknown) => void = () => undefined;
  const getUserMedia = vi.fn(
    () =>
      new Promise((resolve) => {
        allow = resolve;
      }),
  );
  vi.stubGlobal("navigator", {
    ...navigator,
    mediaDevices: { getUserMedia },
  });
  const takePhoto = vi
    .fn()
    .mockResolvedValue(new Blob(["jpeg"], { type: "image/jpeg" }));
  class Capture {
    takePhoto = takePhoto;
  }
  vi.stubGlobal("ImageCapture", Capture);
  phone.call("dcall_photo", "device.camera", "photo");
  await waitFor(() => expect(getUserMedia).toHaveBeenCalledOnce());
  await screen.findByRole("status");

  phone.cancel("dcall_photo");
  await waitFor(() => expect(screen.queryByRole("status")).toBeNull());
  allow(stream);
  await waitFor(() => expect(stop).toHaveBeenCalled());
  await phone.settled();
  expect(takePhoto).not.toHaveBeenCalled();
  expect(phone.uploads()).toEqual([]);
  expect(phone.results("dcall_photo")).toEqual([]);
});

test("a cancel closes the system notification", async () => {
  const phone = await openPhone(["device.notify"]);
  const shown: Array<{ close: ReturnType<typeof vi.fn> }> = [];
  class NotificationStub {
    static permission = "granted";
    static requestPermission = vi.fn();
    onclick: (() => void) | null = null;
    onclose: (() => void) | null = null;
    close = vi.fn(() => this.onclose?.());
    constructor() {
      shown.push(this);
    }
  }
  vi.stubGlobal("Notification", NotificationStub);
  phone.call("dcall_ping", "device.notify", "send", {
    title: "Build done",
    body: "All green",
  });
  await waitFor(() => expect(shown).toHaveLength(1));
  await phone.settled();
  expect(shown[0]?.close).not.toHaveBeenCalled();

  phone.cancel("dcall_ping");
  await waitFor(() => expect(shown[0]?.close).toHaveBeenCalledOnce());
  await waitFor(() => expect(screen.queryByRole("status")).toBeNull());
  await phone.settled();
  expect(phone.results("dcall_ping")).toEqual([]);
});

test("a cancel between upload chunks stops the upload", async () => {
  const phone = await openPhone(["device.files"]);
  const file = new File([new Uint8Array(512 * 1024 + 10)], "clip.webm", {
    type: "video/webm",
  });
  vi.stubGlobal("navigator", {
    ...navigator,
    userActivation: { isActive: true },
  });
  vi.stubGlobal(
    "showOpenFilePicker",
    vi.fn().mockResolvedValue([{ getFile: vi.fn().mockResolvedValue(file) }]),
  );
  const release = phone.holdUploads();
  phone.call("dcall_big", "device.files", "pick", { prompt: "A clip" });
  await waitFor(() => expect(phone.uploads()).toHaveLength(1), slow);
  expect(phone.uploads()[0]?.p).toMatchObject({
    call_id: "dcall_big",
    more: true,
  });

  phone.cancel("dcall_big");
  await waitFor(() => expect(screen.queryByRole("status")).toBeNull());
  release();
  await phone.settled();
  expect(phone.uploads()).toHaveLength(1);
  expect(phone.results("dcall_big")).toEqual([]);
}, 30_000);

test("a closed socket drops every running call", async () => {
  const phone = await openPhone([
    "device.files",
    "device.notify",
    "device.camera",
  ]);
  const { stop, stream } = cameraTrack();
  vi.stubGlobal("navigator", {
    ...navigator,
    userActivation: { isActive: false },
    mediaDevices: { getUserMedia: vi.fn().mockResolvedValue(stream) },
  });
  vi.stubGlobal("Notification", undefined);
  const started = stubRecorder();
  phone.call("dcall_pick", "device.files", "pick", { prompt: "A receipt" });
  phone.call("dcall_ask", "device.notify", "send", {
    title: "Lunch",
    body: "Order now?",
    actions: ["Yes"],
  });
  phone.call("dcall_clip", "device.camera", "clip", { seconds: 10 });
  await screen.findByRole("button", { name: "Choose file" });
  // The file prompt and the notify banner.
  await waitFor(() =>
    expect(screen.getAllByRole("alertdialog")).toHaveLength(2),
  );
  await waitFor(() => expect(started).toHaveBeenCalledOnce());
  expect(stop).not.toHaveBeenCalled();

  phone.drop();
  await waitFor(() => {
    expect(stop).toHaveBeenCalled();
    expect(screen.queryByRole("button", { name: "Choose file" })).toBeNull();
    expect(screen.queryByRole("alertdialog")).toBeNull();
    expect(screen.queryByRole("status")).toBeNull();
  });
  // Nothing is answered or uploaded on the next socket either.
  await waitFor(() => expect(phone.connections()).toBe(2), slow);
  await phone.settled();
  expect(phone.uploads()).toEqual([]);
  for (const id of ["dcall_pick", "dcall_ask", "dcall_clip"]) {
    expect(phone.results(id)).toEqual([]);
  }
}, 30_000);
