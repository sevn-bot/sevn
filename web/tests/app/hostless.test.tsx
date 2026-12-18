import { createElement } from "react";
import { afterEach, expect, test, vi } from "vitest";
import {
  hasServingHost,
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
} from "../support/direct.ts";
import { type NativeBackend, nativeBackend } from "../support/native.ts";

/**
 * Plan 0072 W5.R: the Linux app's pages come from its bundle, so no host serves them
 * (`hasServingHost()` is false on `tauri`). It dials paired hosts only, never its own address,
 * and never lists "This host". In a browser the serving host works as before.
 *
 * The app runs on the real `tauriPlatform` over the fake Rust side; hosts are mock sockets
 * that check the device signature.
 */

const OWN_SOCKET = "ws://localhost:3000/ws";
const HOST_URL = "ws://100.101.102.2:8787/ws";
/** What the page shows only when it has a serving host. */
const SERVED_TEXT =
  /connecting|unavailable|This host|Ping|Secrets|Host control/;

afterEach(async () => {
  const testing = await import("@testing-library/react");
  testing.cleanup();
  setPlatformForTest(null);
  vi.unstubAllGlobals();
  window.history.replaceState(null, "", "/");
});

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

type Mock = Awaited<ReturnType<typeof stubSockets>>;

/**
 * Records every URL the page dials. Call it after the mock servers exist: each one puts its
 * own WebSocket in place.
 */
function recordDials(mock: Mock): string[] {
  const dials: string[] = [];
  const Socket = mock.WebSocket as new (
    url: string,
    protocols?: string | string[],
  ) => object;
  vi.stubGlobal(
    "WebSocket",
    class extends Socket {
      constructor(url: string, protocols?: string | string[]) {
        super(url, protocols);
        dials.push(String(url));
      }
    },
  );
  return dials;
}

async function renderApp(path = "/") {
  window.history.replaceState(null, "", path);
  const testing = await import("@testing-library/react");
  testing.render(createElement(await loadApp()));
  return testing;
}

async function loadApp(): Promise<() => React.ReactNode> {
  const app = (await import("../../src/app/App.tsx")) as {
    default: () => React.ReactNode;
  };
  return app.default;
}

/** Long enough for an (unwanted) dial or fetch to start. */
async function settle(
  testing: typeof import("@testing-library/react"),
): Promise<void> {
  await testing.act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 50));
  });
}

const pageText = () => document.body.textContent ?? "";

test("only the Linux app has no serving host", () => {
  onTauri();
  expect(hasServingHost()).toBe(false);
  onBrowser();
  expect(hasServingHost()).toBe(true);
});

// ---- the app with no paired host ----------------------------------------------------------

test("the app with no hosts opens no socket and leads to pairing", async () => {
  const dials = recordDials(await stubSockets());
  onTauri();
  const testing = await renderApp();
  await testing.screen.findByText("No hosts yet");
  await settle(testing);
  expect(dials).toEqual([]);
  expect(pageText()).not.toMatch(SERVED_TEXT);
  expect(testing.screen.queryByRole("alert")).toBeNull();

  testing.fireEvent.click(
    testing.screen.getByRole("button", { name: "Pair your first host" }),
  );
  expect(window.location.pathname).toBe("/pairing");
  expect(await testing.screen.findByLabelText("Host address")).toBeTruthy();
  expect(testing.screen.getByLabelText("Short code")).toBeTruthy();
  await settle(testing);
  expect(dials).toEqual([]);
});

test.each([
  "/brief",
  "/fleet",
  "/bots/new",
  "/bots/bot_1",
  "/settings/secrets",
  "/settings/host-control",
  "/oauth/callback",
])("the app shows its home on %s, which needs a serving host", async (path) => {
  const dials = recordDials(await stubSockets());
  onTauri();
  const testing = await renderApp(path);
  await testing.screen.findByText("No hosts yet");
  await settle(testing);
  expect(dials).toEqual([]);
  expect(pageText()).not.toMatch(SERVED_TEXT);
});

test("the app's This device page is reachable without a serving host", async () => {
  const dials = recordDials(await stubSockets());
  onTauri();
  const testing = await renderApp("/settings/this-device");
  await testing.screen.findByRole("heading", {
    name: "Settings → This device",
  });
  expect(window.location.pathname).toBe("/settings/this-device");
  expect(pageText()).not.toMatch(SERVED_TEXT);
  expect(testing.screen.queryByText("No hosts yet")).toBeNull();
  await settle(testing);
  expect(dials).toEqual([]);
});

test("the app's devices page has its own settings and no host's devices", async () => {
  const dials = recordDials(await stubSockets());
  onTauri();
  const testing = await renderApp("/settings/devices");
  await testing.screen.findByRole("heading", { name: "This app" });
  await settle(testing);
  expect(
    testing.screen.queryByRole("button", { name: "Start pairing" }),
  ).toBeNull();
  expect(testing.screen.queryByRole("alert")).toBeNull();
  expect(dials).toEqual([]);
});

// ---- a locked keyring ---------------------------------------------------------------------

test("a locked keyring shows its message, not an empty app, and can be retried", async () => {
  const dials = recordDials(await stubSockets());
  const { backend } = onTauri();
  const message = "The login keyring is locked: unlock it and try again";
  backend.failNext("profiles_list", { code: "keyring_locked", message });
  const testing = await renderApp();
  const alert = await testing.screen.findByRole("alert");
  expect(alert.textContent).toBe(message);
  expect(testing.screen.queryByText("No hosts yet")).toBeNull();

  // Still locked: the message stays.
  backend.failNext("profiles_list", { code: "keyring_locked", message });
  const retry = () =>
    testing.fireEvent.click(
      testing.screen.getByRole("button", { name: "Try again" }),
    );
  retry();
  await settle(testing);
  expect(testing.screen.getByRole("alert").textContent).toBe(message);

  // Unlocked.
  retry();
  await testing.screen.findByText("No hosts yet");
  expect(testing.screen.queryByRole("alert")).toBeNull();
  expect(dials).toEqual([]);
});

// ---- a paired host ------------------------------------------------------------------------

async function pairedHost(mock: Mock, platform: Platform): Promise<DirectHost> {
  const key = await newHostKey();
  const { key: deviceKey, pubkey } = await platform.keys.create();
  const { profile } = await makeProfile(
    { host_id: "host_b", name: "Omarchy", direct_url: HOST_URL },
    key,
  );
  await platform.profiles.put({ ...profile, device_key: deviceKey });
  return directHost(mock, {
    url: HOST_URL,
    hostId: "host_b",
    key,
    devicePubkey: pubkey,
    replies: {
      "bots.list": { bots: [{ id: "bot_1", name: "Newsletter" }] },
      "fleet.overview": { waiting: [], bots: [] },
    },
  });
}

test("the app dials its paired host alone and shows that host's bots", async () => {
  const mock = await stubSockets();
  const { platform } = onTauri();
  const host = await pairedHost(mock, platform);
  const dials = recordDials(mock);
  try {
    const testing = await renderApp();
    const region = await testing.screen.findByRole("region", {
      name: "Omarchy",
    });
    await testing.within(region).findByRole("button", { name: "Newsletter" });
    expect(
      testing.within(region).getByRole("img", { name: "reachable" }),
    ).toBeTruthy();
    await settle(testing);
    expect(dials).toEqual([HOST_URL]);
    expect(pageText()).not.toMatch(SERVED_TEXT);
    expect(testing.screen.queryByText("No hosts yet")).toBeNull();

    testing.fireEvent.click(
      testing.screen.getByRole("button", { name: "Newsletter" }),
    );
    expect(window.location.pathname).toBe("/hosts/host_b/bots/bot_1");
  } finally {
    host.stop();
  }
});

// ---- MCP sign-in --------------------------------------------------------------------------

const oauthServer = {
  "mcp.list": {
    servers: [
      { id: "mcp_1", name: "Tracker", transport: "http", auth: "oauth" },
    ],
  },
  "mcp.oauth_start": {
    user_code: "TEST-CODE",
    verification_uri: "https://provider.invalid/device",
  },
};

test("MCP sign-in in the app is by device code, with the app's callback", async () => {
  vi.spyOn(window, "open").mockImplementation(() => null);
  const harness = await startHarness(oauthServer);
  const testing = await import("@testing-library/react");
  try {
    onTauri();
    const McpServers = await loadComponent(
      "../../src/app/bots/McpServers.tsx",
      "McpServers",
    );
    testing.render(createElement(McpServers, { botId: "bot_1" }));
    const device = await testing.screen.findByRole("button", {
      name: "Use device code",
    });
    expect(
      testing.screen.queryByRole("button", { name: /sign in/i }),
    ).toBeNull();
    testing.fireEvent.click(device);
    await testing.screen.findByText("TEST-CODE");
    expect(requestParams(harness.requests, "mcp.oauth_start")).toEqual([
      expect.objectContaining({
        server_id: "mcp_1",
        grant: "device_code",
        redirect_uri: "sevn://oauth/callback",
      }),
    ]);
    // The address itself: the app may have no browser to open it in.
    expect(
      testing.screen
        .getByRole("link", { name: "https://provider.invalid/device" })
        .getAttribute("href"),
    ).toBe("https://provider.invalid/device");
  } finally {
    testing.cleanup();
    harness.stop();
    vi.restoreAllMocks();
  }
});

test("MCP sign-in in a browser keeps both ways and the page's own callback", async () => {
  vi.spyOn(window, "open").mockImplementation(() => null);
  const harness = await startHarness(oauthServer);
  const testing = await import("@testing-library/react");
  try {
    onBrowser();
    const McpServers = await loadComponent(
      "../../src/app/bots/McpServers.tsx",
      "McpServers",
    );
    testing.render(createElement(McpServers, { botId: "bot_1" }));
    testing.fireEvent.click(
      await testing.screen.findByRole("button", { name: "Sign in" }),
    );
    await testing.screen.findByText("TEST-CODE");
    testing.fireEvent.click(
      testing.screen.getByRole("button", { name: "Use device code" }),
    );
    await testing.waitFor(() => {
      expect(
        requestParams(harness.requests, "mcp.oauth_start").map(
          ({ grant, redirect_uri }) => ({ grant, redirect_uri }),
        ),
      ).toEqual([
        {
          grant: "authorization_code",
          redirect_uri: "http://localhost:3000/oauth/callback",
        },
        {
          grant: "device_code",
          redirect_uri: "http://localhost:3000/oauth/callback",
        },
      ]);
    });
    expect(
      await testing.screen.findByRole("link", { name: "Open provider" }),
    ).toBeTruthy();
  } finally {
    testing.cleanup();
    harness.stop();
    vi.restoreAllMocks();
  }
});

// ---- a browser is unchanged ---------------------------------------------------------------

/** The host that serves the page: no pairing, it welcomes the page's own session. */
function servingHost(mock: Mock): {
  stop: () => void;
} {
  const replies: Record<string, Record<string, unknown>> = {
    "system.info": {
      host_id: "host_local",
      version: "0.0.0",
      proto: 1,
      caps: {},
      session_scope: "owner",
    },
    "bots.list": { bots: [] },
    "fleet.overview": { waiting: [], bots: [] },
    "devices.list": { devices: [] },
  };
  const server = new mock.Server(OWN_SOCKET);
  server.on("connection", (socket) => {
    socket.on("message", (data) => {
      const frame = JSON.parse(String(data)) as Record<string, unknown>;
      if (frame.t === "hello") {
        setTimeout(() => {
          socket.send(
            JSON.stringify({ t: "welcome", proto: 1, host_seq: 0, caps: [] }),
          );
        }, 0);
      }
      if (frame.t === "req") {
        socket.send(
          JSON.stringify({
            t: "res",
            id: frame.id,
            r: replies[String(frame.m)] ?? {},
          }),
        );
      }
    });
  });
  return { stop: () => server.stop() };
}

test("a browser still dials and lists the host that serves the page", async () => {
  const mock = await stubSockets();
  const platform = onBrowser();
  const own = servingHost(mock);
  const remote = await pairedHost(mock, platform);
  const dials = recordDials(mock);
  try {
    const testing = await renderApp();
    await testing.screen.findByText("connected");
    await testing.screen.findByText("host_local");
    expect(
      testing.screen.getByRole("region", { name: "This host" }),
    ).toBeTruthy();
    await testing.screen.findByRole("region", { name: "Omarchy" });
    for (const name of ["Ping", "Secrets", "Host control"]) {
      expect(testing.screen.getByRole("button", { name })).toBeTruthy();
    }
    await testing.waitFor(() =>
      expect([...dials].sort()).toEqual([HOST_URL, OWN_SOCKET]),
    );
    expect(testing.screen.queryByText("No hosts yet")).toBeNull();
  } finally {
    own.stop();
    remote.stop();
  }
});

test("a browser's devices page still pairs and lists the serving host's devices", async () => {
  const mock = await stubSockets();
  onBrowser();
  const own = servingHost(mock);
  try {
    const testing = await renderApp("/settings/devices");
    expect(
      await testing.screen.findByRole("button", { name: "Start pairing" }),
    ).toBeTruthy();
    expect(
      testing.screen.queryByRole("heading", { name: "This app" }),
    ).toBeNull();
  } finally {
    own.stop();
  }
});
