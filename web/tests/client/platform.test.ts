import { afterEach, expect, test, vi } from "vitest";
import {
  type DeviceKey,
  detectPlatform,
  newKeyId,
  type Platform,
  platform,
  setPlatformForTest,
  tauriPlatform,
  webPlatform,
} from "../../src/client/platform.ts";
import { type HostProfile, makeProfile } from "../support/direct.ts";
import {
  D3_COMMANDS,
  decodeMessage,
  KEY_ID,
  type NativeBackend,
  nativeBackend,
  verifies,
} from "../support/native.ts";

/**
 * Plan 0072 D2, D3 / D3a, W1.2 (keys, profiles), W1.3 (native parts), W1.4 (portals).
 *
 * Pinned in `web/src/client/platform.ts`: `detectPlatform(scope = globalThis)` picks `tauri`
 * when `__TAURI_INTERNALS__` exists, `web` otherwise; `platform()` memoises it and
 * `setPlatformForTest(p | null)` overrides it. `webPlatform({ idb })` is 0055's WebCrypto +
 * IndexedDB code (`idb: null` → memory store); `tauriPlatform(invoke, listen)` calls only the
 * D3 commands with snake_case arguments: `keys_create {key_id}` (key id from `newKeyId()`,
 * `dk_` + 26 `[a-z2-7]`), `keys_sign {key_id, message_b64}`, `keys_delete {key_id}`,
 * `profiles_list`, `profiles_put {profile}` (the profile carries `device_key_id`, never the
 * handle), `profiles_delete {host_id}`. A native key is `{ native: true, key_id }`.
 * Errors from invoke keep `{code, message}`; `keyring_locked` becomes `KeyringLocked`
 * (`web/src/client/errors.ts`).
 */

type ErrorClass = new (...args: never[]) => Error;

const errorsPath = "../../src/client/errors.ts";
const message = new TextEncoder().encode("sevn-v1|auth|ws|platform-contract");

afterEach(() => {
  vi.unstubAllGlobals();
});

type Subject = {
  name: "web" | "tauri";
  make: () => { platform: Platform; backend?: NativeBackend };
};

const subjects: Subject[] = [
  { name: "web", make: () => ({ platform: webPlatform({ idb: null }) }) },
  {
    name: "tauri",
    make: () => {
      const backend = nativeBackend();
      return {
        platform: tauriPlatform(backend.invoke, backend.listen),
        backend,
      };
    },
  },
];

/** A 0055 profile whose device key is the platform's key. */
async function profileWith(hostId: string, key: DeviceKey) {
  const { profile } = await makeProfile({
    host_id: hostId,
    name: "Mac mini — Küche",
    direct_url: `wss://${hostId}.tailnet.ts.net/ws`,
    scope: "owner",
  });
  // `HostProfile.device_key` widens to `DeviceKey` in W2; the cast is a no-op afterwards.
  return { ...profile, device_key: key as HostProfile["device_key"] };
}

// ---- detection ----------------------------------------------------------------------------

test("detectPlatform picks web without __TAURI_INTERNALS__", () => {
  expect(detectPlatform({}).kind).toBe("web");
  expect(detectPlatform({ __TAURI_INTERNALS__: undefined }).kind).toBe("web");
  expect(detectPlatform().kind).toBe("web");
});

test("detectPlatform picks tauri with the internals stub", () => {
  expect(
    detectPlatform({ __TAURI_INTERNALS__: { invoke: vi.fn() } }).kind,
  ).toBe("tauri");
});

test("the detected tauri platform invokes through window.__TAURI_INTERNALS__", async () => {
  const backend = nativeBackend();
  const internals = {
    invoke: vi.fn((cmd: string, args?: Record<string, unknown>) =>
      backend.invoke(cmd, args),
    ),
    transformCallback: vi.fn(() => 1),
  };
  vi.stubGlobal("__TAURI_INTERNALS__", internals);
  const detected = detectPlatform();
  expect(detected.kind).toBe("tauri");
  const { pubkey } = await detected.keys.create();
  expect(internals.invoke).toHaveBeenCalledTimes(1);
  const [cmd, args] = internals.invoke.mock.calls[0] ?? [];
  expect(cmd).toBe("keys_create");
  expect(args).toEqual({ key_id: expect.stringMatching(KEY_ID) });
  expect(pubkey).toMatch(/^[A-Za-z0-9_-]{43}$/);
});

test("platform() is memoised and setPlatformForTest overrides it", () => {
  const fake = { ...webPlatform({ idb: null }), kind: "tauri" } as Platform;
  try {
    setPlatformForTest(fake);
    expect(platform()).toBe(fake);
    setPlatformForTest(null);
    const first = platform();
    expect(first.kind).toBe("web");
    expect(platform()).toBe(first);
  } finally {
    setPlatformForTest(null);
  }
});

test("the web platform hides native-only features", () => {
  const web = webPlatform({ idb: null });
  expect(web.kind).toBe("web");
  expect(web.notify).toBeUndefined();
  expect(web.tray).toBeUndefined();
  expect(web.autostart).toBeUndefined();
  expect(web.hotkey).toBeUndefined();
  expect(web.portals).toBeUndefined();
});

test("newKeyId is dk_ plus 26 base32 characters, fresh each time", () => {
  const ids = Array.from({ length: 200 }, () => newKeyId());
  for (const id of ids) {
    expect(id).toMatch(KEY_ID);
  }
  expect(new Set(ids).size).toBe(ids.length);
});

// ---- the shared contract ------------------------------------------------------------------

for (const subject of subjects) {
  test(`${subject.name}: a created key signs and the signature verifies against its pubkey`, async () => {
    const { platform: p } = subject.make();
    const { key, pubkey } = await p.keys.create();
    const signature = await p.keys.sign(key, message);
    expect(signature).toMatch(/^[A-Za-z0-9_-]{86}$/);
    expect(await verifies(pubkey, message, signature)).toBe(true);
    expect(
      await verifies(pubkey, new TextEncoder().encode("other"), signature),
    ).toBe(false);
  });

  test(`${subject.name}: each created key is distinct`, async () => {
    const { platform: p } = subject.make();
    const first = await p.keys.create();
    const second = await p.keys.create();
    expect(first.pubkey).not.toBe(second.pubkey);
    expect(
      await verifies(
        first.pubkey,
        message,
        await p.keys.sign(second.key, message),
      ),
    ).toBe(false);
  });

  test(`${subject.name}: profiles put, get, list and delete; the stored key still signs`, async () => {
    const { platform: p } = subject.make();
    const { key, pubkey } = await p.keys.create();
    const mac = await profileWith("host_mac", key);
    const other = await p.keys.create();
    const linux = await profileWith("host_linux", other.key);
    await p.profiles.put(mac);
    await p.profiles.put(linux);

    const got = await p.profiles.get("host_mac");
    expect(got).toEqual(mac);
    expect(
      (await p.profiles.list()).map((profile) => profile.host_id).sort(),
    ).toEqual(["host_linux", "host_mac"]);
    const signature = await p.keys.sign(
      (got as HostProfile).device_key as DeviceKey,
      message,
    );
    expect(await verifies(pubkey, message, signature)).toBe(true);

    await p.profiles.delete("host_mac");
    expect(await p.profiles.get("host_mac")).toBeUndefined();
    expect((await p.profiles.list()).map((profile) => profile.host_id)).toEqual(
      ["host_linux"],
    );
    expect(await p.profiles.get("host_unknown")).toBeUndefined();
  });

  test(`${subject.name}: deleting a key resolves`, async () => {
    const { platform: p } = subject.make();
    const { key } = await p.keys.create();
    await expect(p.keys.delete(key)).resolves.toBeUndefined();
  });
}

// ---- tauri wire format --------------------------------------------------------------------

function tauri(): { p: Platform; backend: NativeBackend } {
  const backend = nativeBackend();
  return { p: tauriPlatform(backend.invoke, backend.listen), backend };
}

test("tauri keys invoke exactly keys_create, keys_sign, keys_delete with snake_case args", async () => {
  const { p, backend } = tauri();
  const { key, pubkey } = await p.keys.create();
  expect(backend.calls).toHaveLength(1);
  const keyId = backend.calls[0]?.args?.key_id;
  expect(backend.calls[0]).toEqual({
    cmd: "keys_create",
    args: { key_id: expect.stringMatching(KEY_ID) },
  });
  expect(key).toEqual({ native: true, key_id: keyId });
  expect(pubkey).toMatch(/^[A-Za-z0-9_-]{43}$/);

  await p.keys.sign(key, message);
  const sign = backend.calls[1];
  expect(sign?.cmd).toBe("keys_sign");
  expect(Object.keys(sign?.args ?? {}).sort()).toEqual([
    "key_id",
    "message_b64",
  ]);
  expect(sign?.args?.key_id).toBe(keyId);
  expect(Array.from(decodeMessage(String(sign?.args?.message_b64)))).toEqual(
    Array.from(message),
  );

  await p.keys.delete(key);
  expect(backend.calls[2]).toEqual({
    cmd: "keys_delete",
    args: { key_id: keyId },
  });
  expect(backend.commands()).toEqual([
    "keys_create",
    "keys_sign",
    "keys_delete",
  ]);
});

test("tauri profiles cross IPC with device_key_id instead of the key handle", async () => {
  const { p, backend } = tauri();
  const { key } = await p.keys.create();
  const keyId = (key as { key_id: string }).key_id;
  const profile = await profileWith("host_mac", key);
  await p.profiles.put(profile);

  const put = backend.calls.find((call) => call.cmd === "profiles_put");
  const { device_key: _handle, ...rest } = profile;
  expect(put?.args).toEqual({
    profile: { ...rest, device_key_id: keyId },
  });
  expect(backend.profiles.get("host_mac")).not.toHaveProperty("device_key");

  const listed = await p.profiles.list();
  expect(listed).toEqual([profile]);
  expect(listed[0]?.device_key).toEqual({ native: true, key_id: keyId });

  await p.profiles.delete("host_mac");
  expect(backend.calls.at(-1)).toEqual({
    cmd: "profiles_delete",
    args: { host_id: "host_mac" },
  });
  for (const cmd of backend.commands()) {
    expect(D3_COMMANDS).toContain(cmd);
  }
});

test("tauri profiles.put is not rejected by post-save cleanup failures", async () => {
  const { p, backend } = tauri();
  const first = await p.keys.create();
  const second = await p.keys.create();
  const old = {
    ...(await profileWith("host_old", first.key)),
    direct_url: "wss://mac.tailnet.ts.net/ws",
  };
  const next = {
    ...(await profileWith("host_mac", second.key)),
    direct_url: "wss://mac.tailnet.ts.net/ws",
  };
  await p.profiles.put(old);
  backend.failNext("profiles_delete", {
    code: "internal",
    message: "cleanup unavailable",
  });
  await expect(p.profiles.put(next)).resolves.toBeUndefined();
  expect(await p.profiles.get("host_mac")).toEqual(next);
  expect(
    await verifies(
      second.pubkey,
      message,
      await p.keys.sign(second.key, message),
    ),
  ).toBe(true);
});

test("tauri keyring_locked surfaces as a typed KeyringLocked error", async () => {
  const errors = (await import(errorsPath)) as { KeyringLocked?: ErrorClass };
  expect(typeof errors.KeyringLocked).toBe("function");
  const KeyringLocked = errors.KeyringLocked as ErrorClass;
  const { p, backend } = tauri();
  const { key } = await p.keys.create();
  const locked = {
    code: "keyring_locked",
    message: "The login keyring is locked",
  };

  backend.failNext("keys_sign", locked);
  const signError = await p.keys.sign(key, message).catch((error) => error);
  expect(signError).toBeInstanceOf(KeyringLocked);
  expect(signError).toBeInstanceOf(Error);
  expect((signError as Error).name).toBe("KeyringLocked");

  backend.failNext("profiles_list", locked);
  await expect(p.profiles.list()).rejects.toBeInstanceOf(KeyringLocked);
  backend.failNext("keys_create", locked);
  await expect(p.keys.create()).rejects.toBeInstanceOf(KeyringLocked);
});

test("tauri keyring_unavailable surfaces as a typed KeyringUnavailable error", async () => {
  const errors = (await import(errorsPath)) as {
    KeyringUnavailable?: ErrorClass;
  };
  expect(typeof errors.KeyringUnavailable).toBe("function");
  const KeyringUnavailable = errors.KeyringUnavailable as ErrorClass;
  const { p, backend } = tauri();
  const { key } = await p.keys.create();
  backend.failNext("keys_sign", {
    code: "keyring_unavailable",
    message: "no Secret Service on the session bus",
  });
  const error = await p.keys.sign(key, message).catch((caught) => caught);
  expect(error).toBeInstanceOf(KeyringUnavailable);
  expect(error).toBeInstanceOf(Error);
  expect((error as Error).name).toBe("KeyringUnavailable");
});

test("tauri profiles.put survives a malformed stored profile URL during cleanup", async () => {
  const { p, backend } = tauri();
  const { key } = await p.keys.create();
  const next = await profileWith("host_mac", key);
  backend.profiles.set("host_broken", {
    host_id: "host_broken",
    name: "Broken",
    host_pubkey: "x",
    host_pubkey_fp: "x",
    transport: "direct",
    direct_url: "not a url",
    allow_plain_ws: false,
    device_id: "dev_x",
    device_key_id: "dk_aaaaaaaaaaaaaaaaaaaaaaaaaa",
    scope: "owner",
  });
  await expect(p.profiles.put(next)).resolves.toBeUndefined();
  expect(await p.profiles.get("host_mac")).toEqual(next);
});

test("tauri keeps the code and message of other invoke errors", async () => {
  const errors = (await import(errorsPath)) as { KeyringLocked?: ErrorClass };
  const { p, backend } = tauri();
  const gone = { native: true, key_id: newKeyId() } as const;
  const error = await p.keys.sign(gone, message).catch((caught) => caught);
  expect(error).toMatchObject({
    code: "not_found",
    message: `no device key ${gone.key_id}`,
  });
  if (errors.KeyringLocked !== undefined) {
    expect(error).not.toBeInstanceOf(errors.KeyringLocked);
  }
  backend.failNext("profiles_put", {
    code: "invalid_input",
    message: "a profile needs host_id and device_key_id",
  });
  const { key } = await p.keys.create();
  await expect(
    p.profiles.put(await profileWith("host_x", key)),
  ).rejects.toMatchObject({ code: "invalid_input" });
});

// ---- tauri native parts (D5) --------------------------------------------------------------

test("tauri tray, autostart and hotkey call their D3 commands", async () => {
  const { p, backend } = tauri();
  backend.results.set("autostart_get", true);
  backend.results.set("hotkey_status", {
    mode: "fallback",
    hyprland: "bind = SUPER SHIFT, S, exec, sevn-app --toggle",
    omarchy: "o",
    gnome: "g",
  });
  await p.tray?.set("some", 2);
  expect(await p.autostart?.get()).toBe(true);
  await p.autostart?.set(false);
  expect(await p.hotkey?.status()).toEqual({
    mode: "fallback",
    hyprland: "bind = SUPER SHIFT, S, exec, sevn-app --toggle",
    omarchy: "o",
    gnome: "g",
  });
  expect(backend.calls).toEqual([
    { cmd: "tray_set", args: { status: "some", waiting: 2 } },
    { cmd: "autostart_get", args: undefined },
    { cmd: "autostart_set", args: { enabled: false } },
    { cmd: "hotkey_status", args: undefined },
  ]);
});

test("tauri notify shows labelled actions and relays action events", async () => {
  const { p, backend } = tauri();
  await p.notify?.show({
    title: "Approval needed",
    body: "Bot wants to run a command on Mac mini",
    tag: "pending:host_mac:pnd_1",
    actions: ["open", "approve", "deny"],
  });
  expect(backend.calls).toEqual([
    {
      cmd: "notify",
      args: {
        title: "Approval needed",
        body: "Bot wants to run a command on Mac mini",
        tag: "pending:host_mac:pnd_1",
        actions: [
          { id: "open", label: "Open" },
          { id: "approve", label: "Approve" },
          { id: "deny", label: "Deny" },
        ],
      },
    },
  ]);

  const seen: Array<{ tag: string; action: string }> = [];
  const stop = p.notify?.onAction((event) => seen.push(event));
  await vi.waitFor(() =>
    expect(backend.listeners("sevn://notify-action")).toBe(1),
  );
  backend.emit("sevn://notify-action", {
    tag: "pending:host_mac:pnd_1",
    action: "approve",
  });
  expect(seen).toEqual([{ tag: "pending:host_mac:pnd_1", action: "approve" }]);
  stop?.();
  await vi.waitFor(() =>
    expect(backend.unlistened).toEqual(["sevn://notify-action"]),
  );
  backend.emit("sevn://notify-action", { tag: "x", action: "open" });
  expect(seen).toHaveLength(1);
});

// ---- tauri portals (D6) -------------------------------------------------------------------

test("tauri portals call the portal_* commands with snake_case args", async () => {
  const { p, backend } = tauri();
  const status = {
    screenshot: true,
    screencast: true,
    file_chooser: true,
    camera: false,
    location: false,
    global_shortcuts: true,
  };
  backend.results.set("portal_status", status);
  backend.results.set("portal_screenshot", "file:///tmp/shot.png");
  backend.results.set("portal_screencast_start", {
    session_id: "s1",
    node_id: 42,
  });
  backend.results.set("portal_file_choose", ["file:///tmp/a.png"]);
  backend.results.set("portal_camera_open", 7);
  backend.results.set("portal_location_get", {
    latitude: 1,
    longitude: 2,
    accuracy: 3,
  });
  const portals = p.portals;
  expect(portals).toBeDefined();
  if (portals === undefined) return;
  expect(await portals.status()).toEqual(status);
  expect(await portals.screenshot()).toBe("file:///tmp/shot.png");
  expect(await portals.screencastStart(["monitor", "window"], false)).toEqual({
    session_id: "s1",
    node_id: 42,
  });
  await portals.screencastStop("s1");
  const filters = [{ name: "Images", patterns: ["*.png"] }];
  expect(await portals.fileChoose(true, filters)).toEqual([
    "file:///tmp/a.png",
  ]);
  expect(await portals.cameraOpen()).toBe(7);
  expect(await portals.locationGet("coarse")).toEqual({
    latitude: 1,
    longitude: 2,
    accuracy: 3,
  });
  expect(backend.calls).toEqual([
    { cmd: "portal_status", args: undefined },
    { cmd: "portal_screenshot", args: undefined },
    {
      cmd: "portal_screencast_start",
      args: { types: ["monitor", "window"], persist: false },
    },
    { cmd: "portal_screencast_stop", args: { session_id: "s1" } },
    { cmd: "portal_file_choose", args: { multiple: true, filters } },
    { cmd: "portal_camera_open", args: undefined },
    { cmd: "portal_location_get", args: { accuracy: "coarse" } },
  ]);
});

test("tauri portal errors keep their code", async () => {
  const { p, backend } = tauri();
  backend.failNext("portal_screenshot", {
    code: "cancelled",
    message: "the user cancelled",
  });
  await expect(p.portals?.screenshot()).rejects.toMatchObject({
    code: "cancelled",
  });
  backend.failNext("portal_camera_open", {
    code: "unavailable",
    message: "no Camera portal",
  });
  await expect(p.portals?.cameraOpen()).rejects.toMatchObject({
    code: "unavailable",
  });
});

test("tauri refuses a profile carrying an X25519 push key", async () => {
  const { p } = tauri();
  const { key } = await p.keys.create();
  const profile = await profileWith("host_mac", key);
  await expect(
    p.profiles.put({
      ...profile,
      device_key_x25519: key,
    } as never),
  ).rejects.toThrow(/X25519 push keys/);
});
