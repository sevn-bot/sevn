import { createElement } from "react";
import { afterEach, expect, test, vi } from "vitest";
import {
  type Platform,
  setPlatformForTest,
  tauriPlatform,
  webPlatform,
} from "../../src/client/platform.ts";
import { requestParams, startHarness } from "../chat/host.ts";
import { loadComponent } from "../support/components.ts";
import {
  type DirectHost,
  directHost,
  makeProfile,
  newHostKey,
  stubSockets,
  until,
} from "../support/direct.ts";
import { type NativeBackend, nativeBackend } from "../support/native.ts";

/**
 * Plan 0072 WF (the WV findings), web side. Decisions in the wave plan's "Wave WF" table.
 *
 * F1: on `tauri`, hiding the page keeps paired host connections open (a hidden window still
 *   gets notifications); a browser still closes them while hidden.
 * F3: `KeyringLocked` while signing gives the status `"keyring_locked"`, keeps redialling with
 *   the normal backoff and connects once signing works; the UI shows the keyring message, never
 *   "no longer paired". Any other signing error halts as before.
 * F7: in the app an MCP App card shows a fixed text instead of a blank frame.
 * F10: leaving the portal card stops a running screen cast.
 */

type Mock = Awaited<ReturnType<typeof stubSockets>>;
type HostsApi = {
  start: () => void;
  stop: () => void;
  onEvent: (
    h: (hostId: string, e: { s: number; k: string }) => void,
  ) => () => void;
  onStatus: (h: (hostId: string, s: string) => void) => () => void;
  status: (hostId: string) => string;
  error: (hostId: string) => Error | null;
};

const URL_B = "ws://100.101.102.2:8787/ws";
const LOCKED = {
  code: "keyring_locked",
  message: "the login keyring is locked: unlock it and try again",
};
const running: DirectHost[] = [];

afterEach(async () => {
  for (const host of running.splice(0)) host.stop();
  const testing = await import("@testing-library/react");
  testing.cleanup();
  setPlatformForTest(null);
  setVisibility("visible");
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  window.history.replaceState(null, "", "/");
});

function setVisibility(state: "visible" | "hidden"): void {
  Object.defineProperty(document, "visibilityState", {
    configurable: true,
    get: () => state,
  });
  Object.defineProperty(document, "hidden", {
    configurable: true,
    get: () => state === "hidden",
  });
  document.dispatchEvent(new Event("visibilitychange"));
}

function onTauri(): { platform: Platform; backend: NativeBackend } {
  const backend = nativeBackend();
  backend.results.set("autostart_get", false);
  backend.results.set("hotkey_status", { mode: "x11" });
  const platform = tauriPlatform(backend.invoke, backend.listen);
  setPlatformForTest(platform);
  return { platform, backend };
}

function onBrowser(): Platform {
  const platform = webPlatform({ idb: null });
  setPlatformForTest(platform);
  return platform;
}

/** One paired host whose device key lives on `platform` (native on tauri). */
async function pairedHost(mock: Mock, platform: Platform, scope = "owner") {
  const key = await newHostKey();
  const { key: deviceKey, pubkey } = await platform.keys.create();
  const { profile } = await makeProfile(
    {
      host_id: "host_b",
      name: "Omarchy",
      direct_url: URL_B,
      scope: scope as "owner",
    },
    key,
  );
  const stored = { ...profile, device_key: deviceKey };
  await platform.profiles.put(stored);
  const host = await directHost(mock, {
    url: URL_B,
    hostId: "host_b",
    key,
    devicePubkey: pubkey,
    replies: {
      "bots.list": { bots: [{ id: "bot_1", name: "Newsletter" }] },
      "fleet.overview": { waiting: [], bots: [] },
    },
  });
  running.push(host);
  return { host, profile: stored };
}

async function createHosts(profiles: unknown[]): Promise<HostsApi> {
  const specifier = "../../src/client/hosts.ts";
  const mod = (await import(specifier)) as {
    createHosts: (o: { profiles: unknown[] }) => HostsApi;
  };
  return mod.createHosts({ profiles });
}

const authCount = (host: DirectHost) =>
  host.connections.filter((frames) => frames.some((f) => f.t === "auth"))
    .length;

// ---- F1: a hidden window keeps its hosts --------------------------------------------------

test("F1: in the app, hiding the page keeps the paired connection and its events", async () => {
  const mock = await stubSockets();
  const { platform } = onTauri();
  const { host, profile } = await pairedHost(mock, platform);
  const hosts = await createHosts([profile]);
  const seen: number[] = [];
  hosts.onEvent((_id, event) => seen.push(event.s));
  hosts.start();
  try {
    await until(() => hosts.status("host_b") === "connected");
    setVisibility("hidden");
    await new Promise((resolve) => setTimeout(resolve, 100));
    expect(hosts.status("host_b")).toBe("connected");
    expect(host.connections).toHaveLength(1);
    host.event(1, "pending.created", { pending_id: "pending_1" });
    await until(() => seen.length === 1);
    expect(seen).toEqual([1]);
  } finally {
    hosts.stop();
  }
});

test("F1: a hidden app still raises the native notice for an approval", async () => {
  const mock = await stubSockets();
  const { platform, backend } = onTauri();
  const { host } = await pairedHost(mock, platform);
  const testing = await import("@testing-library/react");
  const app = (await import("../../src/app/App.tsx")) as {
    default: () => React.ReactNode;
  };
  testing.render(createElement(app.default));
  await testing.screen.findByRole(
    "button",
    { name: "Newsletter" },
    { timeout: 4000 },
  );
  setVisibility("hidden");
  await new Promise((resolve) => setTimeout(resolve, 100));
  host.event(1, "pending.created", {
    pending_id: "pending_1",
    kind: "approval",
  });
  await testing.waitFor(() =>
    expect(backend.calls.filter((c) => c.cmd === "notify")).toEqual([
      expect.objectContaining({
        args: expect.objectContaining({ tag: "pending:host_b:pending_1" }),
      }),
    ]),
  );
});

test("F1: a browser still closes paired connections while hidden and reopens them", async () => {
  const mock = await stubSockets();
  const platform = onBrowser();
  const { host, profile } = await pairedHost(mock, platform);
  const hosts = await createHosts([profile]);
  hosts.start();
  try {
    await until(() => hosts.status("host_b") === "connected");
    setVisibility("hidden");
    expect(hosts.status("host_b")).toBe("idle");
    setVisibility("visible");
    await until(() => hosts.status("host_b") === "connected");
    expect(host.connections).toHaveLength(2);
  } finally {
    hosts.stop();
  }
});

// ---- F3: a locked keyring is not "no longer paired" ---------------------------------------

test("F3: a locked keyring gives keyring_locked, redials with backoff and connects once unlocked", async () => {
  const mock = await stubSockets();
  const { platform, backend } = onTauri();
  const { host, profile } = await pairedHost(mock, platform);
  const seen: string[] = [];
  backend.failEvery("keys_sign", LOCKED);
  const hosts = await createHosts([profile]);
  hosts.onStatus((_id, status) => seen.push(status));
  hosts.start();
  try {
    await until(() => hosts.status("host_b") === "keyring_locked");
    // The normal backoff (500 ms first), not a tight loop.
    await new Promise((resolve) => setTimeout(resolve, 250));
    expect(host.connections).toHaveLength(1);
    await until(() => host.connections.length >= 2, 3000);
    await until(() => hosts.status("host_b") === "keyring_locked", 3000);
    expect(authCount(host)).toBe(0);
    backend.failEvery("keys_sign", null);
    await until(() => hosts.status("host_b") === "connected", 6000);
    expect(authCount(host)).toBe(1);
    expect(seen).not.toContain("unauthorized");
  } finally {
    hosts.stop();
  }
});

const UNAVAILABLE = {
  code: "keyring_unavailable",
  message: "no Secret Service on the session bus",
};

test("F3: an unavailable keyring retries with backoff and shows its own message", async () => {
  const mock = await stubSockets();
  const { platform, backend } = onTauri();
  const { host, profile } = await pairedHost(mock, platform);
  const seen: string[] = [];
  backend.failEvery("keys_sign", UNAVAILABLE);
  const hosts = await createHosts([profile]);
  hosts.onStatus((_id, status) => seen.push(status));
  hosts.start();
  try {
    await until(() => hosts.status("host_b") === "keyring_unavailable");
    const { problemText } = await import("../../src/app/hosts/useHosts.ts");
    expect(problemText("keyring_unavailable", hosts.error("host_b"))).toMatch(
      /Secret Service is unavailable/i,
    );
    await until(() => host.connections.length >= 2, 3000);
    expect(authCount(host)).toBe(0);
    backend.failEvery("keys_sign", null);
    await until(() => hosts.status("host_b") === "connected", 6000);
    expect(authCount(host)).toBe(1);
    expect(seen).not.toContain("unauthorized");
  } finally {
    hosts.stop();
  }
});

test("F3: the app shows the keyring message for a locked keyring, not 'no longer paired'", async () => {
  const mock = await stubSockets();
  const { platform, backend } = onTauri();
  await pairedHost(mock, platform);
  backend.failEvery("keys_sign", LOCKED);
  const testing = await import("@testing-library/react");
  const app = (await import("../../src/app/App.tsx")) as {
    default: () => React.ReactNode;
  };
  testing.render(createElement(app.default));
  const region = await testing.screen.findByRole("region", {
    name: "Omarchy",
  });
  await testing.waitFor(
    () => expect(region.textContent).toMatch(/the login keyring is locked/i),
    { timeout: 3000 },
  );
  expect(region.textContent).not.toMatch(/no longer paired/i);
  backend.failEvery("keys_sign", null);
  await testing
    .within(region)
    .findByRole("img", { name: "reachable" }, { timeout: 6000 });
  expect(region.textContent).not.toMatch(/keyring is locked|no longer paired/i);
});

test.each([
  ["not_found", "no device key dk_x"],
  ["internal", "the Secret Service failed"],
])(
  "F3: a %s signing error still halts as unauthorized",
  async (code, message) => {
    const mock = await stubSockets();
    const { platform, backend } = onTauri();
    const { host, profile } = await pairedHost(mock, platform);
    backend.failEvery("keys_sign", { code, message });
    const hosts = await createHosts([profile]);
    hosts.start();
    try {
      await until(() => hosts.status("host_b") === "unauthorized");
      await new Promise((resolve) => setTimeout(resolve, 800));
      expect(host.connections).toHaveLength(1);
      expect(hosts.status("host_b")).toBe("unauthorized");
    } finally {
      hosts.stop();
    }
  },
);

// ---- F7: MCP App cards in the app ---------------------------------------------------------

const CARD_TEXT =
  "This attachment cannot be shown in the Linux app yet. Open this chat in a browser to use it.";

test("F7: an MCP App card in the app says it cannot be shown, with no frame", async () => {
  const harness = await startHarness({ "apps.read": { html: "<p>x</p>" } });
  const testing = await import("@testing-library/react");
  try {
    onTauri();
    const McpAppFrame = await loadComponent(
      "../../src/app/genui/McpAppFrame.tsx",
      "McpAppFrame",
    );
    for (const paired of [undefined, { botId: "bot_1", messageId: "m_1" }]) {
      const { container, unmount } = testing.render(
        createElement(McpAppFrame, {
          attachmentId: "fixture",
          surfaceId: "frame",
          title: "MCP app",
          ...(paired === undefined ? {} : { paired }),
        }),
      );
      await testing.screen.findByText(CARD_TEXT);
      expect(container.querySelector("iframe")).toBeNull();
      unmount();
    }
    expect(requestParams(harness.requests, "apps.read")).toEqual([]);
  } finally {
    testing.cleanup();
    harness.stop();
  }
});

test("F7: in a browser the MCP App card is still the sandboxed frame", async () => {
  const testing = await import("@testing-library/react");
  onBrowser();
  const McpAppFrame = await loadComponent(
    "../../src/app/genui/McpAppFrame.tsx",
    "McpAppFrame",
  );
  testing.render(
    createElement(McpAppFrame, {
      attachmentId: "fixture",
      surfaceId: "frame",
      title: "MCP app",
    }),
  );
  const frame = await testing.screen.findByTitle("MCP app");
  expect(frame.tagName).toBe("IFRAME");
  expect(testing.screen.queryByText(CARD_TEXT)).toBeNull();
});

// ---- F10: leaving the portal card stops the cast ------------------------------------------

async function renderPortals(backend: NativeBackend) {
  backend.results.set("portal_status", {
    screenshot: true,
    screencast: true,
    file_chooser: true,
    camera: true,
    location: true,
    global_shortcuts: true,
  });
  const testing = await import("@testing-library/react");
  const PortalsCard = await loadComponent(
    "../../src/app/devices/PortalsCard.tsx",
    "PortalsCard",
  );
  const view = testing.render(createElement(PortalsCard));
  const row = (await testing.screen.findByText("Screen cast")).closest("li");
  if (row === null) throw new Error("no screen cast row");
  await testing.within(row).findByText("available");
  return { testing, view, row };
}

const stops = (backend: NativeBackend) =>
  backend.calls.filter((call) => call.cmd === "portal_screencast_stop");

test("F10: leaving the portal card stops a running cast", async () => {
  const { backend } = onTauri();
  backend.results.set("portal_screencast_start", {
    node_id: 42,
    session_id: "cast_1",
  });
  const { testing, view, row } = await renderPortals(backend);
  testing.fireEvent.click(
    testing.within(row).getByRole("button", { name: "Try" }),
  );
  await testing.within(row).findByText(/PipeWire node 42/);
  expect(stops(backend)).toEqual([]);
  view.unmount();
  await testing.waitFor(() =>
    expect(stops(backend)).toEqual([
      { cmd: "portal_screencast_stop", args: { session_id: "cast_1" } },
    ]),
  );
});

test("F10: leaving the card while a cast start is pending stops the late session", async () => {
  const { backend } = onTauri();
  let releaseStart!: () => void;
  const gate = new Promise<void>((resolve) => {
    releaseStart = resolve;
  });
  let startRequested = false;
  const delayed = tauriPlatform(
    async <T,>(cmd: string, args?: Record<string, unknown>): Promise<T> => {
      if (cmd === "portal_screencast_start") {
        startRequested = true;
        await gate;
      }
      return backend.invoke<T>(cmd, args);
    },
    backend.listen,
  );
  setPlatformForTest(delayed);
  backend.results.set("portal_screencast_start", {
    node_id: 43,
    session_id: "cast_late",
  });
  const { testing, view, row } = await renderPortals(backend);
  testing.fireEvent.click(
    testing.within(row).getByRole("button", { name: "Try" }),
  );
  await testing.waitFor(() => expect(startRequested).toBe(true));
  view.unmount();
  releaseStart();
  await testing.waitFor(() =>
    expect(stops(backend)).toEqual([
      { cmd: "portal_screencast_stop", args: { session_id: "cast_late" } },
    ]),
  );
});

test("F10: unmounting while Stop is in flight reuses the stop without a second command", async () => {
  const { backend } = onTauri();
  backend.results.set("portal_screencast_start", {
    node_id: 42,
    session_id: "cast_stop",
  });
  let releaseStop!: () => void;
  const gate = new Promise<void>((resolve) => {
    releaseStop = resolve;
  });
  let stopRequested = false;
  const delayed = tauriPlatform(
    async <T,>(cmd: string, args?: Record<string, unknown>): Promise<T> => {
      if (cmd === "portal_screencast_stop") {
        stopRequested = true;
        await gate;
      }
      return backend.invoke<T>(cmd, args);
    },
    backend.listen,
  );
  setPlatformForTest(delayed);
  const { testing, view, row } = await renderPortals(backend);
  testing.fireEvent.click(
    testing.within(row).getByRole("button", { name: "Try" }),
  );
  await testing.within(row).findByText(/PipeWire node 42/);
  testing.fireEvent.click(
    testing.within(row).getByRole("button", { name: "Stop" }),
  );
  await testing.waitFor(() => expect(stopRequested).toBe(true));
  view.unmount();
  releaseStop();
  await testing.waitFor(() => expect(stops(backend)).toHaveLength(1));
  expect(stops(backend)[0]).toEqual({
    cmd: "portal_screencast_stop",
    args: { session_id: "cast_stop" },
  });
});

test("F10: a failed cleanup stop is retried with the same session id", async () => {
  const { backend } = onTauri();
  backend.results.set("portal_screencast_start", {
    node_id: 44,
    session_id: "cast_retry",
  });
  backend.failNext("portal_screencast_stop", {
    code: "internal",
    message: "the portal closed",
  });
  const { testing, view, row } = await renderPortals(backend);
  testing.fireEvent.click(
    testing.within(row).getByRole("button", { name: "Try" }),
  );
  await testing.within(row).findByText(/PipeWire node 44/);
  view.unmount();
  await testing.waitFor(() => expect(stops(backend)).toHaveLength(2), {
    timeout: 2000,
  });
  expect(
    stops(backend).every((call) => call.args?.session_id === "cast_retry"),
  ).toBe(true);
});

test("F10: leaving the card with no cast running stops nothing", async () => {
  const { backend } = onTauri();
  const { view } = await renderPortals(backend);
  view.unmount();
  await new Promise((resolve) => setTimeout(resolve, 50));
  expect(stops(backend)).toEqual([]);
});

// ---- tray status mapping (moved here from Rust `tray::status_for`, F12) -------------------

test("trayStatus maps reachable hosts to all, some or none", async () => {
  const { trayStatus } = await import("../../src/app/hosts/useHosts.ts");
  const table: Array<[number, number, string]> = [
    [0, 0, "none"],
    [0, 3, "none"],
    [1, 3, "some"],
    [2, 3, "some"],
    [3, 3, "all"],
    [1, 1, "all"],
  ];
  for (const [reachable, total, expected] of table) {
    expect(trayStatus(reachable, total), `${reachable}/${total}`).toBe(
      expected,
    );
  }
});
