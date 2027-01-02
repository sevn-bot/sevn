/**
 * Plan 0072 test helpers: a fake of the Linux app's Rust side (the D3 commands) behind a Tauri
 * `invoke`, built on WebCrypto only. It never imports product code.
 *
 * Arguments and results go through a JSON round trip, as Tauri IPC does, so a CryptoKey or a
 * Uint8Array that would not survive the real bridge does not survive here either.
 */
import { b64u, unb64u } from "./direct.ts";

export type Call = { cmd: string; args: Record<string, unknown> | undefined };

export type IpcError = { code: string; message: string };

export type NativeBackend = {
  invoke: <T>(cmd: string, args?: Record<string, unknown>) => Promise<T>;
  listen: (
    event: string,
    callback: (payload: unknown) => void,
  ) => Promise<() => void>;
  calls: Call[];
  /** Commands invoked so far, in order. */
  commands: () => string[];
  /** The next call of `cmd` rejects with `error` (the serialised Rust `AppError`). */
  failNext: (cmd: string, error: IpcError) => void;
  /** Every call of `cmd` rejects with `error` until called again with null. */
  failEvery: (cmd: string, error: IpcError | null) => void;
  /** Deliver a Rust event to every listener of `event`. */
  emit: (event: string, payload: unknown) => void;
  listeners: (event: string) => number;
  unlistened: string[];
  /** Results for commands that only report state. */
  results: Map<string, unknown>;
  profiles: Map<string, Record<string, unknown>>;
};

export const D3_COMMANDS = [
  "keys_create",
  "keys_sign",
  "keys_delete",
  "profiles_list",
  "profiles_put",
  "profiles_delete",
  "notify",
  "tray_set",
  "autostart_get",
  "autostart_set",
  "hotkey_status",
  "portal_status",
  "portal_screenshot",
  "portal_screencast_start",
  "portal_screencast_stop",
  "portal_file_choose",
  "portal_camera_open",
  "portal_location_get",
] as const;

export const KEY_ID = /^dk_[a-z2-7]{26}$/;

function jsonClone<T>(value: T): T {
  return value === undefined ? value : (JSON.parse(JSON.stringify(value)) as T);
}

/** Base64 or base64url, with or without padding (the D3 alphabet is not pinned). */
export function decodeMessage(text: string): Uint8Array {
  if (!/^[A-Za-z0-9+/_-]*={0,2}$/.test(text)) {
    throw new Error(`message_b64 is not base64: ${text}`);
  }
  return unb64u(text.replace(/=+$/, ""));
}

function stringArg(args: Record<string, unknown> | undefined, name: string) {
  const value = args?.[name];
  if (typeof value !== "string") {
    throw { code: "invalid_input", message: `${name} must be a string` };
  }
  return value;
}

export function nativeBackend(): NativeBackend {
  const pairs = new Map<string, CryptoKeyPair>();
  const profiles = new Map<string, Record<string, unknown>>();
  const failures = new Map<string, IpcError>();
  const always = new Map<string, IpcError>();
  const handlers = new Map<string, Set<(payload: unknown) => void>>();
  const calls: Call[] = [];
  const unlistened: string[] = [];
  const results = new Map<string, unknown>();

  async function run(
    cmd: string,
    args: Record<string, unknown> | undefined,
  ): Promise<unknown> {
    switch (cmd) {
      case "keys_create": {
        const keyId = stringArg(args, "key_id");
        if (!KEY_ID.test(keyId)) {
          throw { code: "invalid_input", message: `bad key id ${keyId}` };
        }
        const pair = (await crypto.subtle.generateKey(
          { name: "Ed25519" },
          true,
          ["sign", "verify"],
        )) as CryptoKeyPair;
        pairs.set(keyId, pair);
        return b64u(
          new Uint8Array(await crypto.subtle.exportKey("raw", pair.publicKey)),
        );
      }
      case "keys_sign": {
        const keyId = stringArg(args, "key_id");
        const pair = pairs.get(keyId);
        if (pair === undefined) {
          throw { code: "not_found", message: `no device key ${keyId}` };
        }
        const message = decodeMessage(stringArg(args, "message_b64"));
        return b64u(
          new Uint8Array(
            await crypto.subtle.sign(
              { name: "Ed25519" },
              pair.privateKey,
              Uint8Array.from(message),
            ),
          ),
        );
      }
      case "keys_delete":
        pairs.delete(stringArg(args, "key_id"));
        return null;
      case "profiles_list":
        return [...profiles.values()];
      case "profiles_put": {
        const profile = args?.profile as Record<string, unknown> | undefined;
        if (
          typeof profile?.host_id !== "string" ||
          typeof profile.device_key_id !== "string"
        ) {
          throw {
            code: "invalid_input",
            message: "a profile needs host_id and device_key_id",
          };
        }
        profiles.set(profile.host_id, profile);
        return null;
      }
      case "profiles_delete": {
        const hostId = stringArg(args, "host_id");
        const keyId = profiles.get(hostId)?.device_key_id;
        if (typeof keyId === "string") {
          pairs.delete(keyId);
        }
        profiles.delete(hostId);
        return null;
      }
      default:
        if (!(D3_COMMANDS as readonly string[]).includes(cmd)) {
          throw { code: "internal", message: `command ${cmd} not found` };
        }
        return results.has(cmd) ? results.get(cmd) : null;
    }
  }

  const invoke = async <T>(
    cmd: string,
    args?: Record<string, unknown>,
  ): Promise<T> => {
    const sent = jsonClone(args);
    calls.push({ cmd, args: sent });
    const failure = failures.get(cmd);
    if (failure !== undefined) {
      failures.delete(cmd);
      throw jsonClone(failure);
    }
    const lasting = always.get(cmd);
    if (lasting !== undefined) {
      throw jsonClone(lasting);
    }
    return jsonClone(await run(cmd, sent)) as T;
  };

  const listen = (event: string, callback: (payload: unknown) => void) => {
    const set = handlers.get(event) ?? new Set();
    set.add(callback);
    handlers.set(event, set);
    return Promise.resolve(() => {
      set.delete(callback);
      unlistened.push(event);
    });
  };

  return {
    invoke,
    listen,
    calls,
    commands: () => calls.map((call) => call.cmd),
    failNext: (cmd, error) => {
      failures.set(cmd, error);
    },
    failEvery: (cmd, error) => {
      if (error === null) always.delete(cmd);
      else always.set(cmd, error);
    },
    emit: (event, payload) => {
      for (const handler of handlers.get(event) ?? []) {
        handler(jsonClone(payload));
      }
    },
    listeners: (event) => handlers.get(event)?.size ?? 0,
    unlistened,
    results,
    profiles,
  };
}

/** True when `signature` is a valid Ed25519 signature by `pubkey` over `message`. */
export async function verifies(
  pubkey: string,
  message: Uint8Array,
  signature: string,
): Promise<boolean> {
  const key = await crypto.subtle.importKey(
    "raw",
    Uint8Array.from(unb64u(pubkey)),
    { name: "Ed25519" },
    false,
    ["verify"],
  );
  return crypto.subtle.verify(
    { name: "Ed25519" },
    key,
    Uint8Array.from(unb64u(signature)),
    Uint8Array.from(message),
  );
}
