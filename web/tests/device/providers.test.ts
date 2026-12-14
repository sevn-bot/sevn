/**
 * Web device providers (plan 0085 D2, D4, D7) with mocked browser APIs.
 *
 * Pinned module `web/src/client/device/index.ts`:
 * - `WEB_CAPS`: `device.camera`, `device.location`, `device.notify`, `device.files`;
 * - `setCapEnabled(cap, on)`, `isCapEnabled(cap)`, `onCapsChange(fn) => unsubscribe`
 *   (the "Settings -> This device" toggles, persisted in localStorage);
 * - `advertisedCaps(): Promise<string[]>`: enabled caps whose OS permission is granted or
 *   still promptable (`navigator.permissions` missing counts as promptable);
 * - `handleDeviceCall(call, env?)`: answers one `device.call` frame with a `device.result`
 *   frame; `env.upload(blob, name) => Promise<attachment_id>` uploads media first;
 * - `deviceActivity`: `{ current(), subscribe(fn) }`, the calls running now.
 * A refusal is `{ ok: false, error: { code: "device_refused", message: reason,
 * data: { reason } } }` with reason `capability_off`, `os_permission_denied`, `user_denied`
 * or `not_visible`.
 */
import { afterEach, beforeEach, expect, vi } from "vitest";
import { red } from "../support/red.ts";

type Result = {
  t: string;
  call_id: string;
  ok: boolean;
  data?: Record<string, unknown>;
  attachment_ids?: string[];
  error?: { code: string; message: string; data?: { reason?: string } };
};

type Call = {
  t: "device.call";
  call_id: string;
  cap: string;
  action: string;
  args: Record<string, unknown>;
  bot_id: string;
  turn_id: string;
};

type DeviceModule = {
  WEB_CAPS: readonly string[];
  setCapEnabled: (cap: string, on: boolean) => void;
  isCapEnabled: (cap: string) => boolean;
  advertisedCaps: () => Promise<string[]>;
  handleDeviceCall: (
    call: Call,
    env?: { upload?: (blob: Blob, name: string) => Promise<string> },
  ) => Promise<Result>;
  deviceActivity: {
    current: () => Array<{ call_id: string; cap: string }>;
    subscribe: (fn: () => void) => () => void;
  };
};

async function load(): Promise<DeviceModule> {
  const specifier = "../../src/client/device/index.ts";
  return (await import(specifier)) as DeviceModule;
}

function deviceCall(
  cap: string,
  action: string,
  args: Record<string, unknown> = {},
): Call {
  return {
    t: "device.call",
    call_id: `dcall_${cap}_${action}`,
    cap,
    action,
    args,
    bot_id: "bot_fixture",
    turn_id: "turn_fixture",
  };
}

function expectRefused(result: Result, reason: string, callId: string): void {
  expect(result.t).toBe("device.result");
  expect(result.call_id).toBe(callId);
  expect(result.ok).toBe(false);
  expect(result.error?.code).toBe("device_refused");
  expect(result.error?.data?.reason).toBe(reason);
  expect(result.error?.message).toContain(reason);
}

function setVisibility(state: "visible" | "hidden"): void {
  Object.defineProperty(document, "visibilityState", {
    configurable: true,
    get: () => state,
  });
}

function camera(stop = vi.fn()) {
  const track = { kind: "video", stop };
  const stream = { getTracks: () => [track], getVideoTracks: () => [track] };
  const getUserMedia = vi.fn().mockResolvedValue(stream);
  vi.stubGlobal("navigator", {
    ...navigator,
    mediaDevices: { getUserMedia },
  });
  const photo = new Blob(["jpeg"], { type: "image/jpeg" });
  class ImageCaptureStub {
    takePhoto = vi.fn().mockResolvedValue(photo);
    grabFrame = vi.fn();
  }
  vi.stubGlobal("ImageCapture", ImageCaptureStub);
  return { getUserMedia, stop, photo };
}

beforeEach(() => {
  vi.resetModules();
  localStorage.clear();
  setVisibility("visible");
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  localStorage.clear();
});

red("W4")(
  "the web client offers camera, location, notify and files",
  async () => {
    const device = await load();
    expect([...device.WEB_CAPS].sort()).toEqual([
      "device.camera",
      "device.files",
      "device.location",
      "device.notify",
    ]);
    for (const cap of device.WEB_CAPS) {
      expect(device.isCapEnabled(cap)).toBe(false);
    }
  },
);

red("W4")(
  "only enabled caps with a granted or promptable permission are advertised",
  async () => {
    const device = await load();
    expect(await device.advertisedCaps()).toEqual([]);
    device.setCapEnabled("device.camera", true);
    device.setCapEnabled("device.files", true);
    const states: Record<string, string> = { camera: "prompt" };
    const query = vi.fn(async ({ name }: { name: string }) => ({
      state: states[name] ?? "granted",
    }));
    vi.stubGlobal("navigator", { ...navigator, permissions: { query } });
    expect((await device.advertisedCaps()).sort()).toEqual([
      "device.camera",
      "device.files",
    ]);
    states.camera = "denied";
    expect(await device.advertisedCaps()).toEqual(["device.files"]);
    vi.stubGlobal("navigator", { ...navigator, permissions: undefined });
    expect((await device.advertisedCaps()).sort()).toEqual([
      "device.camera",
      "device.files",
    ]);
  },
);

red("W4")(
  "a capability that is off is refused without touching the browser",
  async () => {
    const device = await load();
    const { getUserMedia } = camera();
    const call = deviceCall("device.camera", "photo");
    expectRefused(
      await device.handleDeviceCall(call),
      "capability_off",
      call.call_id,
    );
    expect(getUserMedia).not.toHaveBeenCalled();
    const shell = deviceCall("device.shell", "run", { command: "uptime" });
    expectRefused(
      await device.handleDeviceCall(shell),
      "capability_off",
      shell.call_id,
    );
  },
);

red("W4")(
  "camera.photo takes a still frame, uploads it and stops the camera",
  async () => {
    const device = await load();
    device.setCapEnabled("device.camera", true);
    const { getUserMedia, stop, photo } = camera();
    const upload = vi.fn().mockResolvedValue("att_photo");
    const call = deviceCall("device.camera", "photo", {
      facing: "environment",
    });
    const result = await device.handleDeviceCall(call, { upload });
    expect(getUserMedia).toHaveBeenCalledOnce();
    const constraints = getUserMedia.mock.calls[0]?.[0] as {
      video: { facingMode?: string };
    };
    expect(constraints.video.facingMode).toBe("environment");
    expect(upload).toHaveBeenCalledOnce();
    expect(upload.mock.calls[0]?.[0]).toBe(photo);
    expect(result).toMatchObject({
      t: "device.result",
      call_id: call.call_id,
      ok: true,
      attachment_ids: ["att_photo"],
    });
    expect(stop).toHaveBeenCalled();
  },
);

red("W4")(
  "camera.photo maps a blocked camera to os_permission_denied",
  async () => {
    const device = await load();
    device.setCapEnabled("device.camera", true);
    const getUserMedia = vi
      .fn()
      .mockRejectedValue(new DOMException("blocked", "NotAllowedError"));
    vi.stubGlobal("navigator", {
      ...navigator,
      mediaDevices: { getUserMedia },
    });
    const upload = vi.fn();
    const call = deviceCall("device.camera", "photo");
    expectRefused(
      await device.handleDeviceCall(call, { upload }),
      "os_permission_denied",
      call.call_id,
    );
    expect(upload).not.toHaveBeenCalled();
  },
);

red("W4")(
  "camera and file picking need a visible tab (not_visible)",
  async () => {
    const device = await load();
    device.setCapEnabled("device.camera", true);
    device.setCapEnabled("device.files", true);
    const { getUserMedia } = camera();
    const picker = vi.fn();
    vi.stubGlobal("showOpenFilePicker", picker);
    setVisibility("hidden");
    const photo = deviceCall("device.camera", "photo");
    expectRefused(
      await device.handleDeviceCall(photo),
      "not_visible",
      photo.call_id,
    );
    const pick = deviceCall("device.files", "pick", { prompt: "A receipt" });
    expectRefused(
      await device.handleDeviceCall(pick),
      "not_visible",
      pick.call_id,
    );
    expect(getUserMedia).not.toHaveBeenCalled();
    expect(picker).not.toHaveBeenCalled();
  },
);

red("W4")(
  "camera.clip records with MediaRecorder for at most 10 seconds",
  async () => {
    vi.useFakeTimers();
    const device = await load();
    device.setCapEnabled("device.camera", true);
    camera();
    const clip = new Blob(["webm"], { type: "video/webm" });
    const recorders: Recorder[] = [];
    class Recorder extends EventTarget {
      static isTypeSupported = () => true;
      mimeType = "video/webm";
      state = "inactive";
      start = vi.fn(() => {
        this.state = "recording";
      });
      stop = vi.fn(() => {
        this.state = "inactive";
        const event = new Event("dataavailable");
        Object.defineProperty(event, "data", { value: clip });
        this.dispatchEvent(event);
        this.dispatchEvent(new Event("stop"));
      });
      constructor() {
        super();
        recorders.push(this);
      }
    }
    vi.stubGlobal("MediaRecorder", Recorder);
    const upload = vi.fn().mockResolvedValue("att_clip");
    const call = deviceCall("device.camera", "clip", { seconds: 30 });
    const pending = device.handleDeviceCall(call, { upload });
    await vi.advanceTimersByTimeAsync(0);
    expect(recorders).toHaveLength(1);
    expect(recorders[0]?.start).toHaveBeenCalled();
    await vi.advanceTimersByTimeAsync(9_000);
    expect(recorders[0]?.stop).not.toHaveBeenCalled();
    await vi.advanceTimersByTimeAsync(1_000);
    expect(recorders[0]?.stop).toHaveBeenCalled();
    const result = await pending;
    expect(upload.mock.calls[0]?.[0]).toBe(clip);
    expect(result).toMatchObject({ ok: true, attachment_ids: ["att_clip"] });
  },
);

function geolocation(
  outcome:
    | { coords: { latitude: number; longitude: number; accuracy: number } }
    | { code: number; message: string },
) {
  const getCurrentPosition = vi.fn(
    (
      ok: (position: unknown) => void,
      fail: (error: unknown) => void,
      _options?: PositionOptions,
    ) => {
      if ("coords" in outcome) ok({ coords: outcome.coords, timestamp: 0 });
      else fail({ ...outcome, PERMISSION_DENIED: 1 });
    },
  );
  vi.stubGlobal("navigator", {
    ...navigator,
    geolocation: { getCurrentPosition },
  });
  return getCurrentPosition;
}

const AMSTERDAM = { latitude: 52.373128, longitude: 4.892543, accuracy: 12 };

red("W4")(
  "location.get asks for high accuracy only when the grant is precise",
  async () => {
    const device = await load();
    device.setCapEnabled("device.location", true);
    const getCurrentPosition = geolocation({ coords: AMSTERDAM });
    const precise = deviceCall("device.location", "get", { precise: true });
    const exact = await device.handleDeviceCall(precise);
    expect(getCurrentPosition.mock.calls[0]?.[2]?.enableHighAccuracy).toBe(
      true,
    );
    expect(exact).toMatchObject({
      ok: true,
      data: { lat: 52.373128, lon: 4.892543, accuracy_m: 12 },
    });

    const coarse = deviceCall("device.location", "get", { precise: false });
    const rough = await device.handleDeviceCall(coarse);
    expect(getCurrentPosition.mock.calls[1]?.[2]?.enableHighAccuracy).not.toBe(
      true,
    );
    expect(rough.ok).toBe(true);
    expect(rough.data?.lat).toBe(52.37);
    expect(rough.data?.lon).toBe(4.89);
  },
);

red("W4")(
  "location.get maps a denied prompt to os_permission_denied",
  async () => {
    const device = await load();
    device.setCapEnabled("device.location", true);
    geolocation({ code: 1, message: "User denied Geolocation" });
    const call = deviceCall("device.location", "get", { precise: false });
    expectRefused(
      await device.handleDeviceCall(call),
      "os_permission_denied",
      call.call_id,
    );
  },
);

red("W4")(
  "notify.send uses the Notifications API when it is granted",
  async () => {
    const device = await load();
    device.setCapEnabled("device.notify", true);
    const shown: Array<{ title: string; options?: NotificationOptions }> = [];
    let latest: { onclick: ((event: Event) => void) | null } | undefined;
    class NotificationStub {
      static permission = "granted";
      static requestPermission = vi.fn();
      onclick: ((event: Event) => void) | null = null;
      close = vi.fn();
      constructor(title: string, options?: NotificationOptions) {
        shown.push({ title, options });
        latest = this;
      }
    }
    vi.stubGlobal("Notification", NotificationStub);
    const call = deviceCall("device.notify", "send", {
      title: "Lunch",
      body: "Order now?",
    });
    const pending = device.handleDeviceCall(call);
    await vi.waitFor(() => expect(shown).toHaveLength(1));
    expect(shown[0]?.title).toBe("Lunch");
    expect(shown[0]?.options?.body).toBe("Order now?");
    expect(document.querySelector("[role=alertdialog]")).toBeNull();
    latest?.onclick?.(new Event("click"));
    expect(await pending).toMatchObject({ ok: true, data: { action: "open" } });
    expect(NotificationStub.requestPermission).not.toHaveBeenCalled();
  },
);

red("W4")("notify.send refuses when notifications are blocked", async () => {
  const device = await load();
  device.setCapEnabled("device.notify", true);
  const blocked = { permission: "denied", requestPermission: vi.fn() };
  vi.stubGlobal("Notification", blocked);
  const call = deviceCall("device.notify", "send", { title: "T", body: "B" });
  expectRefused(
    await device.handleDeviceCall(call),
    "os_permission_denied",
    call.call_id,
  );
});

red("W4")(
  "files.pick uploads the chosen file through showOpenFilePicker",
  async () => {
    const device = await load();
    device.setCapEnabled("device.files", true);
    const file = new File(["total 12"], "receipt.pdf", {
      type: "application/pdf",
    });
    const picker = vi
      .fn()
      .mockResolvedValue([{ getFile: vi.fn().mockResolvedValue(file) }]);
    vi.stubGlobal("showOpenFilePicker", picker);
    const upload = vi.fn().mockResolvedValue("att_receipt");
    const call = deviceCall("device.files", "pick", { prompt: "A receipt" });
    const result = await device.handleDeviceCall(call, { upload });
    expect(picker).toHaveBeenCalledOnce();
    expect(upload).toHaveBeenCalledWith(file, "receipt.pdf");
    expect(result).toMatchObject({ ok: true, attachment_ids: ["att_receipt"] });
  },
);

red("W4")("files.pick maps a cancelled picker to user_denied", async () => {
  const device = await load();
  device.setCapEnabled("device.files", true);
  vi.stubGlobal(
    "showOpenFilePicker",
    vi.fn().mockRejectedValue(new DOMException("cancelled", "AbortError")),
  );
  const upload = vi.fn();
  const call = deviceCall("device.files", "pick", { prompt: "A receipt" });
  expectRefused(
    await device.handleDeviceCall(call, { upload }),
    "user_denied",
    call.call_id,
  );
  expect(upload).not.toHaveBeenCalled();
});

red("W4")(
  "files.pick falls back to an input element without showOpenFilePicker",
  async () => {
    const device = await load();
    device.setCapEnabled("device.files", true);
    vi.stubGlobal("showOpenFilePicker", undefined);
    const file = new File(["hello"], "notes.txt", { type: "text/plain" });
    const click = vi
      .spyOn(HTMLInputElement.prototype, "click")
      .mockImplementation(function (this: HTMLInputElement) {
        expect(this.type).toBe("file");
        Object.defineProperty(this, "files", {
          configurable: true,
          value: [file],
        });
        this.dispatchEvent(new Event("change"));
      });
    const upload = vi.fn().mockResolvedValue("att_notes");
    const call = deviceCall("device.files", "pick", { prompt: "Notes" });
    const result = await device.handleDeviceCall(call, { upload });
    expect(click).toHaveBeenCalledOnce();
    expect(upload).toHaveBeenCalledWith(file, "notes.txt");
    expect(result).toMatchObject({ ok: true, attachment_ids: ["att_notes"] });
  },
);

red("W4")("deviceActivity lists a call only while it runs", async () => {
  const device = await load();
  device.setCapEnabled("device.camera", true);
  let release: (stream: unknown) => void = () => undefined;
  const track = { kind: "video", stop: vi.fn() };
  const getUserMedia = vi.fn(
    () =>
      new Promise((resolve) => {
        release = resolve;
      }),
  );
  vi.stubGlobal("navigator", { ...navigator, mediaDevices: { getUserMedia } });
  vi.stubGlobal(
    "ImageCapture",
    class {
      takePhoto = vi.fn().mockResolvedValue(new Blob(["jpeg"]));
    },
  );
  const changes = vi.fn();
  const unsubscribe = device.deviceActivity.subscribe(changes);
  const call = deviceCall("device.camera", "photo");
  const pending = device.handleDeviceCall(call, {
    upload: vi.fn().mockResolvedValue("att_1"),
  });
  await vi.waitFor(() => expect(getUserMedia).toHaveBeenCalled());
  expect(device.deviceActivity.current()).toMatchObject([
    { call_id: call.call_id, cap: "device.camera" },
  ]);
  release({ getTracks: () => [track], getVideoTracks: () => [track] });
  await pending;
  expect(device.deviceActivity.current()).toEqual([]);
  expect(changes).toHaveBeenCalled();
  unsubscribe();
});
