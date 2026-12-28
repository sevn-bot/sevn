/**
 * The platform adapter (plan 0072 D2). The browser keeps 0055's IndexedDB + WebCrypto code; the
 * Linux app (Tauri) stores keys and profiles in the Secret Service through the D3 commands, so
 * the private key never reaches the webview. Native-only features are optional fields: the
 * shared UI hides what the platform lacks instead of forking screens.
 */
import { invoke as tauriInvoke } from "@tauri-apps/api/core";
import { listen as tauriListen } from "@tauri-apps/api/event";
import { KeyringLocked, KeyringUnavailable, NativeError } from "./errors.ts";
import {
  type DeviceKey,
  exportPublicKey,
  generateDeviceKey,
  isNativeKey,
  type NativeKey,
  signWithCryptoKey,
  toBase64Url,
} from "./keys.ts";
import {
  assertSameIdentity,
  type HostProfile,
  memoryProfileStore,
  openProfileStore,
  type ProfileStore,
  sameProfileOrigin,
} from "./profiles.ts";

/** A device key: a non-extractable WebCrypto key (web) or a handle to a Secret Service item. */
export type { DeviceKey } from "./keys.ts";

export type PlatformKeys = {
  create(): Promise<{ key: DeviceKey; pubkey: string }>;
  sign(key: DeviceKey, message: Uint8Array): Promise<string>;
  delete(key: DeviceKey): Promise<void>;
};

export type NativeNoticeAction = "open" | "approve" | "deny";

export type NativeNotice = {
  title: string;
  body: string;
  tag: string;
  actions: NativeNoticeAction[];
};

export type NoticeActionEvent = { tag: string; action: string };

export type PlatformNotify = {
  show(notice: NativeNotice): Promise<void>;
  onAction(callback: (event: NoticeActionEvent) => void): () => void;
};

export type TrayStatus = "all" | "some" | "none";

export type PlatformTray = {
  set(status: TrayStatus, waiting: number): Promise<void>;
};

export type PlatformAutostart = {
  get(): Promise<boolean>;
  set(enabled: boolean): Promise<void>;
};

export type HotkeyStatus = {
  mode: "portal" | "x11" | "fallback";
  hyprland?: string;
  omarchy?: string;
  gnome?: string;
  /** Portal mode under Hyprland: the `global` bind the compositor needs to fire the key. */
  hyprland_global?: string;
  omarchy_global?: string;
};

export type PlatformHotkey = {
  status(): Promise<HotkeyStatus>;
};

export type PortalStatus = {
  screenshot: boolean;
  screencast: boolean;
  file_chooser: boolean;
  camera: boolean;
  location: boolean;
  global_shortcuts: boolean;
};

export type ScreencastSession = { session_id: string; node_id: number };
export type FileFilter = { name: string; patterns: string[] };
export type PortalLocation = {
  latitude: number;
  longitude: number;
  accuracy: number;
};

export type PlatformPortals = {
  status(): Promise<PortalStatus>;
  screenshot(): Promise<string>;
  screencastStart(
    types: Array<"monitor" | "window">,
    persist: boolean,
  ): Promise<ScreencastSession>;
  screencastStop(sessionId: string): Promise<void>;
  fileChoose(multiple: boolean, filters: FileFilter[]): Promise<string[]>;
  cameraOpen(): Promise<number>;
  locationGet(accuracy: "coarse" | "exact"): Promise<PortalLocation>;
};

export type Platform = {
  kind: "web" | "tauri";
  /** Whether this platform stores and uses the per-host X25519 push key (plan 0080 D7). */
  push: boolean;
  keys: PlatformKeys;
  profiles: ProfileStore;
  notify?: PlatformNotify;
  tray?: PlatformTray;
  autostart?: PlatformAutostart;
  hotkey?: PlatformHotkey;
  portals?: PlatformPortals;
};

export type Invoke = <T>(
  cmd: string,
  args?: Record<string, unknown>,
) => Promise<T>;

export type Listen = (
  event: string,
  callback: (payload: unknown) => void,
) => Promise<() => void>;

export type WebPlatformOptions = { idb?: IDBFactory | null };

// ---- web ---------------------------------------------------------------------------------

/**
 * The browser: 0055's non-extractable WebCrypto keys, kept inside the profile rows of the
 * IndexedDB store (`idb: null`, or a browser without IndexedDB, keeps them in memory).
 */
export function webPlatform(options: WebPlatformOptions = {}): Platform {
  const factory =
    options.idb === undefined
      ? typeof indexedDB === "undefined"
        ? null
        : indexedDB
      : options.idb;
  return {
    kind: "web",
    push: true,
    keys: {
      create: async () => {
        const pair = await generateDeviceKey();
        return {
          key: pair.privateKey,
          pubkey: await exportPublicKey(pair.publicKey),
        };
      },
      sign: async (key, message) => {
        if (isNativeKey(key)) {
          throw new Error(
            "a key held by the Linux app cannot sign in a browser",
          );
        }
        return signWithCryptoKey(key, message);
      },
      // The key lives in its profile row and goes with it.
      delete: async () => undefined,
    },
    profiles:
      factory === null ? memoryProfileStore() : openProfileStore(factory),
  };
}

// ---- tauri (the Linux app) ------------------------------------------------------------------

const BASE32 = "abcdefghijklmnopqrstuvwxyz234567";
const KEY_ID_TOKEN = 26;

/** The Rust event a notification action arrives on (`notify::NOTIFY_ACTION_EVENT`). */
const NOTIFY_ACTION_EVENT = "sevn://notify-action";

const ACTION_LABELS: Record<NativeNoticeAction, string> = {
  open: "Open",
  approve: "Approve",
  deny: "Deny",
};

function noticeActionEvent(payload: unknown): NoticeActionEvent | null {
  if (typeof payload !== "object" || payload === null) {
    return null;
  }
  const { tag, action } = payload as { tag?: unknown; action?: unknown };
  return typeof tag === "string" && typeof action === "string"
    ? { tag, action }
    : null;
}

/** A new native key id: `dk_` and 26 base32 characters. */
export function newKeyId(): string {
  const bytes = crypto.getRandomValues(new Uint8Array(KEY_ID_TOKEN));
  let token = "";
  for (const byte of bytes) {
    // 256 is a multiple of 32, so every character is equally likely.
    token += BASE32[byte % BASE32.length];
  }
  return `dk_${token}`;
}

/** An `invoke` rejection as a typed error: `{code, message}` from Rust, or a bare string. */
function nativeError(error: unknown): Error {
  if (typeof error === "object" && error !== null) {
    const { code, message } = error as { code?: unknown; message?: unknown };
    if (typeof code === "string" && typeof message === "string") {
      if (code === "keyring_locked") {
        return new KeyringLocked(message);
      }
      if (code === "keyring_unavailable") {
        return new KeyringUnavailable(message);
      }
      return new NativeError(code, message);
    }
  }
  return new NativeError(
    "internal",
    typeof error === "string" ? error : String(error),
  );
}

function nativeKey(key: DeviceKey): NativeKey {
  if (!isNativeKey(key)) {
    throw new Error("the Linux app signs only with keys it holds itself");
  }
  return key;
}

/** The wire form of a profile: `device_key_id` instead of the key handle. */
function toWire(profile: HostProfile): Record<string, unknown> {
  if (profile.device_key_x25519 !== undefined) {
    throw new Error("this app does not support X25519 push keys");
  }
  const { device_key, ...rest } = profile;
  return { ...rest, device_key_id: nativeKey(device_key).key_id };
}

function fromWire(row: unknown): HostProfile | null {
  if (typeof row !== "object" || row === null) {
    return null;
  }
  const {
    device_key_id,
    device_key_x25519: _noPushKey,
    ...rest
  } = row as Record<string, unknown>;
  if (typeof device_key_id !== "string" || typeof rest.host_id !== "string") {
    return null;
  }
  return {
    ...rest,
    device_key: { native: true, key_id: device_key_id },
  } as HostProfile;
}

/**
 * The Linux app: keys and profiles in the Secret Service through the D3 commands. The webview
 * holds only `{ native: true, key_id }` handles; Rust signs.
 */
export function tauriPlatform(invoke: Invoke, listen?: Listen): Platform {
  async function call<T>(
    cmd: string,
    args?: Record<string, unknown>,
  ): Promise<T> {
    try {
      return await invoke<T>(cmd, args);
    } catch (error) {
      throw nativeError(error);
    }
  }

  async function list(): Promise<HostProfile[]> {
    const rows = await call<unknown[]>("profiles_list");
    return rows.flatMap((row) => {
      const profile = fromWire(row);
      return profile === null ? [] : [profile];
    });
  }

  const profiles: ProfileStore = {
    get: async (hostId) =>
      (await list()).find((profile) => profile.host_id === hostId),
    // The same rules as the browser stores: refuse an identity change, and replace older
    // profiles at this origin (their keys go with them).
    put: async (profile) => {
      const existing = await list();
      const previous = existing.find((old) => old.host_id === profile.host_id);
      assertSameIdentity(previous, profile);
      const keyId = nativeKey(profile.device_key).key_id;
      await call<null>("profiles_put", { profile: toWire(profile) });
      // Once saved, cleanup failures must not reject put: pairDevice's catch would delete
      // the new key while the profile now references it.
      for (const old of existing) {
        try {
          if (old !== previous && sameProfileOrigin(old, profile)) {
            await call<null>("profiles_delete", { host_id: old.host_id });
          }
        } catch {
          // A malformed old row or a failed delete leaves the saved profile intact.
        }
      }
      if (
        previous !== undefined &&
        isNativeKey(previous.device_key) &&
        previous.device_key.key_id !== keyId
      ) {
        await call<null>("keys_delete", {
          key_id: previous.device_key.key_id,
        }).catch(() => undefined);
      }
    },
    delete: async (hostId) => {
      await call<null>("profiles_delete", { host_id: hostId });
    },
    list,
  };

  const notify: PlatformNotify = {
    show: async (notice) => {
      await call<null>("notify", {
        title: notice.title,
        body: notice.body,
        tag: notice.tag,
        actions: notice.actions.map((id) => ({ id, label: ACTION_LABELS[id] })),
      });
    },
    onAction: (callback) => {
      if (listen === undefined) {
        return () => undefined;
      }
      let active = true;
      const stop = listen(NOTIFY_ACTION_EVENT, (payload) => {
        const event = noticeActionEvent(payload);
        if (active && event !== null) {
          callback(event);
        }
      });
      return () => {
        active = false;
        void stop.then((unlisten) => unlisten()).catch(() => undefined);
      };
    },
  };

  return {
    kind: "tauri",
    push: false,
    notify,
    tray: {
      set: async (status, waiting) => {
        await call<null>("tray_set", { status, waiting });
      },
    },
    autostart: {
      get: () => call<boolean>("autostart_get"),
      set: async (enabled) => {
        await call<null>("autostart_set", { enabled });
      },
    },
    hotkey: {
      status: () => call<HotkeyStatus>("hotkey_status"),
    },
    portals: {
      status: () => call<PortalStatus>("portal_status"),
      screenshot: () => call<string>("portal_screenshot"),
      screencastStart: (types, persist) =>
        call<ScreencastSession>("portal_screencast_start", { types, persist }),
      screencastStop: async (sessionId) => {
        await call<null>("portal_screencast_stop", { session_id: sessionId });
      },
      fileChoose: (multiple, filters) =>
        call<string[]>("portal_file_choose", { multiple, filters }),
      cameraOpen: () => call<number>("portal_camera_open"),
      locationGet: (accuracy) =>
        call<PortalLocation>("portal_location_get", { accuracy }),
    },
    keys: {
      create: async () => {
        const key: NativeKey = { native: true, key_id: newKeyId() };
        const pubkey = await call<string>("keys_create", {
          key_id: key.key_id,
        });
        return { key, pubkey };
      },
      sign: (key, message) =>
        call<string>("keys_sign", {
          key_id: nativeKey(key).key_id,
          message_b64: toBase64Url(message),
        }),
      delete: async (key) => {
        if (isNativeKey(key)) {
          await call<null>("keys_delete", { key_id: key.key_id });
        }
      },
    },
    profiles,
  };
}

// ---- detection --------------------------------------------------------------------------------

/** `tauri` when the Tauri bridge is present (the Linux app's webview), else `web`. */
export function detectPlatform(
  scope: { __TAURI_INTERNALS__?: unknown } = globalThis as {
    __TAURI_INTERNALS__?: unknown;
  },
): Platform {
  if (
    scope.__TAURI_INTERNALS__ === undefined ||
    scope.__TAURI_INTERNALS__ === null
  ) {
    return webPlatform();
  }
  return tauriPlatform(
    (cmd, args) => tauriInvoke(cmd, args),
    (event, callback) =>
      tauriListen(event, (delivered) => {
        callback(delivered.payload);
      }),
  );
}

let current: Platform | null = null;

/** The platform this page runs on, detected once. */
export function platform(): Platform {
  current ??= detectPlatform();
  return current;
}

/**
 * Whether a host serves this page, so the page has its own connection. The Linux app's pages
 * come from its bundle: it reaches paired hosts only.
 */
export function hasServingHost(): boolean {
  return platform().kind !== "tauri";
}

/** Replace the detected platform (tests); `null` detects again on the next call. */
export function setPlatformForTest(next: Platform | null): void {
  current = next;
}
