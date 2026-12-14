/**
 * The platform adapter (plan 0072 D2). The browser keeps 0055's IndexedDB + WebCrypto code; the
 * Linux app (Tauri) stores keys and profiles in the Secret Service through the D3 commands, so
 * the private key never reaches the webview. Native-only features are optional fields: the
 * shared UI hides what the platform lacks instead of forking screens.
 */
import type { ProfileStore } from "./profiles.ts";

/** A device key: a non-extractable WebCrypto key (web) or a handle to a Secret Service item. */
export type DeviceKey =
  | CryptoKey
  | { readonly native: true; readonly key_id: string };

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

function notImplemented(): never {
  throw new Error("not implemented");
}

export function webPlatform(_options?: WebPlatformOptions): Platform {
  return notImplemented();
}

export function tauriPlatform(_invoke: Invoke, _listen?: Listen): Platform {
  return notImplemented();
}

export function detectPlatform(_scope?: {
  __TAURI_INTERNALS__?: unknown;
}): Platform {
  return notImplemented();
}

export function platform(): Platform {
  return notImplemented();
}

export function setPlatformForTest(_platform: Platform | null): void {
  notImplemented();
}

/** A new native key id: `dk_` and 26 base32 characters. */
export function newKeyId(): string {
  return notImplemented();
}
