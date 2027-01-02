/**
 * The browser as a device (plan 0085 D2, D4, D6, D7).
 *
 * Two gates guard every capability on this side: the app toggle under Settings → This
 * device (kept in localStorage) and the browser's own permission. The host checks the
 * owner's grant first; this module decides last and answers each `device.call` frame with a
 * `device.result` frame. Media is uploaded with `env.upload` before the result names it.
 */
import { askCameraPermission, cameraCall } from "./camera.ts";
import { filesCall } from "./files.ts";
import { askLocationPermission, locationCall } from "./location.ts";
import {
  askNotifyPermission,
  notificationPermission,
  notifyCall,
} from "./notify.ts";
import {
  type DeviceCallFrame,
  type DeviceEnv,
  DeviceRefusal,
  onAbort,
  type ProviderResult,
  type RefusalReason,
  Watched,
} from "./refusal.ts";

export type { PickPrompt } from "./files.ts";
export { pickPrompts } from "./files.ts";
export type { NotifyPrompt } from "./notify.ts";
export { hasNotificationApi, notifyPrompts } from "./notify.ts";
export type { DeviceCallFrame, DeviceEnv, RefusalReason } from "./refusal.ts";
export { DeviceRefusal } from "./refusal.ts";

export const WEB_CAPS = [
  "device.camera",
  "device.location",
  "device.notify",
  "device.files",
] as const;

export type WebCap = (typeof WEB_CAPS)[number];

export const CAP_LABELS: Record<WebCap, string> = {
  "device.camera": "Camera",
  "device.location": "Location",
  "device.notify": "Notifications",
  "device.files": "Files",
};

const ENABLED_KEY = "sevn.device.caps";
const ASKED_KEY = "sevn.device.asked";

// `navigator.permissions` names; files has no permission of its own.
const PERMISSION_NAMES: Partial<Record<WebCap, string>> = {
  "device.camera": "camera",
  "device.location": "geolocation",
  "device.notify": "notifications",
};

export function isWebCap(cap: string): cap is WebCap {
  return (WEB_CAPS as readonly string[]).includes(cap);
}

function readList(key: string): WebCap[] {
  try {
    const raw: unknown = JSON.parse(localStorage.getItem(key) ?? "[]");
    return Array.isArray(raw)
      ? raw.filter((item): item is WebCap => isWebCap(String(item)))
      : [];
  } catch {
    return [];
  }
}

function writeList(key: string, caps: WebCap[]): void {
  try {
    localStorage.setItem(key, JSON.stringify(caps));
  } catch {
    // Private mode without storage: the toggle lasts for this page only.
  }
}

const capsListeners = new Set<(caps: string[]) => void>();

export function enabledCaps(): string[] {
  return readList(ENABLED_KEY);
}

export function isCapEnabled(cap: string): boolean {
  return isWebCap(cap) && readList(ENABLED_KEY).includes(cap);
}

/** Flip the app toggle for one capability; listeners get the enabled list. */
export function setCapEnabled(cap: string, on: boolean): void {
  if (!isWebCap(cap)) return;
  const current = readList(ENABLED_KEY);
  if (current.includes(cap) === on) return;
  const next = on
    ? WEB_CAPS.filter((item) => item === cap || current.includes(item))
    : current.filter((item) => item !== cap);
  writeList(ENABLED_KEY, next);
  for (const listener of [...capsListeners]) listener([...next]);
}

export function onCapsChange(fn: (caps: string[]) => void): () => void {
  capsListeners.add(fn);
  return () => {
    capsListeners.delete(fn);
  };
}

/** Whether the OS permission prompt for `cap` was already answered "yes" once here. */
export function wasAsked(cap: string): boolean {
  return isWebCap(cap) && readList(ASKED_KEY).includes(cap);
}

/**
 * Turn a capability on from Settings: the first time, ask the OS permission once. A refused
 * prompt, or a permission the browser blocked since, leaves the toggle off and throws a
 * {@link DeviceRefusal}.
 */
export async function enableCap(cap: string): Promise<void> {
  if (!isWebCap(cap)) throw new DeviceRefusal("unsupported");
  if ((await permissionState(cap)) === "denied") {
    throw new DeviceRefusal("os_permission_denied");
  }
  if (!wasAsked(cap)) {
    await askPermission(cap);
    writeList(ASKED_KEY, [...readList(ASKED_KEY), cap]);
  }
  setCapEnabled(cap, true);
}

async function askPermission(cap: WebCap): Promise<void> {
  try {
    if (cap === "device.camera") await askCameraPermission();
    else if (cap === "device.location") await askLocationPermission();
    else if (cap === "device.notify") await askNotifyPermission();
  } catch (error) {
    throw error instanceof DeviceRefusal
      ? error
      : new DeviceRefusal("os_permission_denied");
  }
}

type PermissionsApi = {
  query: (descriptor: { name: string }) => Promise<{ state: string }>;
};

async function permissionState(cap: WebCap): Promise<string> {
  if (cap === "device.notify" && notificationPermission() === "denied") {
    return "denied";
  }
  const name = PERMISSION_NAMES[cap];
  const permissions = (navigator as { permissions?: PermissionsApi })
    .permissions;
  if (
    name === undefined ||
    permissions === undefined ||
    permissions === null ||
    typeof permissions.query !== "function"
  ) {
    return "prompt";
  }
  try {
    return (await permissions.query({ name })).state;
  } catch {
    // Firefox and Safari do not know every permission name: still promptable.
    return "prompt";
  }
}

/** Enabled caps whose OS permission is granted or still promptable (D2). */
export async function advertisedCaps(): Promise<string[]> {
  const enabled = readList(ENABLED_KEY);
  const states = await Promise.all(enabled.map(permissionState));
  return enabled.filter((_, index) => states[index] !== "denied");
}

export type DeviceActivity = { call_id: string; cap: string; action: string };

const activity = new Watched<DeviceActivity>();

/** The device calls running now, for the in-use banner. */
export const deviceActivity = {
  current: (): DeviceActivity[] => activity.current(),
  subscribe: (fn: () => void): (() => void) => activity.subscribe(fn),
};

export type DeviceResultFrame = {
  t: "device.result";
  call_id: string;
  ok: boolean;
  data?: Record<string, unknown>;
  attachment_ids?: string[];
  error?: {
    code: "device_refused";
    message: string;
    data: { reason: RefusalReason };
  };
};

/**
 * Answer one `device.call` frame; never throws. `null` when `env.signal` aborted: the host
 * stopped waiting, so nothing is sent (D11d).
 */
export async function handleDeviceCall(
  call: DeviceCallFrame,
  env: DeviceEnv = {},
): Promise<DeviceResultFrame | null> {
  if (!isCapEnabled(call.cap)) return refused(call.call_id, "capability_off");
  const running: DeviceActivity = {
    call_id: call.call_id,
    cap: call.cap,
    action: call.action,
  };
  activity.add(running);
  try {
    // Leave at once on an abort; a browser prompt that is still open may settle much later.
    const dropped = new Promise<null>((resolve) => {
      onAbort(env.signal, () => resolve(null));
    });
    const result = await Promise.race([dropped, run(call, env)]);
    if (result === null || env.signal?.aborted) return null;
    return {
      t: "device.result",
      call_id: call.call_id,
      ok: true,
      data: result.data ?? {},
      attachment_ids: result.attachment_ids ?? [],
    };
  } catch (error) {
    if (env.signal?.aborted) return null;
    return refused(
      call.call_id,
      error instanceof DeviceRefusal ? error.reason : "failed",
    );
  } finally {
    activity.remove(running);
  }
}

function run(call: DeviceCallFrame, env: DeviceEnv): Promise<ProviderResult> {
  const args = call.args ?? {};
  switch (call.cap) {
    case "device.camera":
      return cameraCall(call.action, args, env);
    case "device.location":
      return locationCall(call.action, args);
    case "device.notify":
      return notifyCall(call.call_id, call.action, args, env.signal);
    case "device.files":
      return filesCall(call.call_id, call.action, args, env);
    default:
      return Promise.reject(new DeviceRefusal("capability_off"));
  }
}

function refused(callId: string, reason: RefusalReason): DeviceResultFrame {
  return {
    t: "device.result",
    call_id: callId,
    ok: false,
    error: {
      code: "device_refused",
      message: `device refused: ${reason}`,
      data: { reason },
    },
  };
}
