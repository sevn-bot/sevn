/**
 * Web review findings (plan 0085 D11, WV round 1: F1, F5, F6, F7, F12).
 *
 * Pinned:
 * - the device card in Chat and on the Fleet dashboard shows the card text, the tool name and
 *   the arguments, with the three options, and answers `pending.answer` with `option_id`;
 *   Fleet reads `text`, `options`, `name` and `args` of the `fleet.overview` waiting item;
 * - `notify.send` with `actions` uses the page banner unless the browser supports actions
 *   (`Notification.maxActions`), and any call does when `new Notification` throws;
 * - `DeviceGrants` creates a grant: selects labelled Device (value = device id) and Capability
 *   (value = `device.<cap>`), a "Precise location" checkbox shown only for location, and an
 *   "Allow access" button that calls `device_grants.grant`;
 * - a PNG still is uploaded as `photo.png`;
 * - a capability the browser blocks later cannot be switched On in Settings.
 */
import { QueryClientProvider } from "@tanstack/react-query";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import type { ReactNode } from "react";
import { createElement } from "react";
import { afterEach, beforeEach, expect, vi } from "vitest";
import type { HostClient } from "../../src/client/connection.ts";
import {
  loadChat,
  loadDashboard,
  requestParams,
  startHarness,
} from "../chat/host.ts";
import { loadComponent } from "../support/components.ts";
import { red } from "../support/red.ts";

type DeviceModule = {
  isCapEnabled: (cap: string) => boolean;
  setCapEnabled: (cap: string, on: boolean) => void;
  handleDeviceCall: (
    call: Record<string, unknown>,
    env?: { upload?: (blob: Blob, name: string) => Promise<string> },
  ) => Promise<{ ok: boolean; data?: Record<string, unknown> }>;
};

async function loadDevice(): Promise<DeviceModule> {
  const path = "../../src/client/device/index.ts";
  return (await import(path)) as DeviceModule;
}

function deviceCall(
  cap: string,
  action: string,
  args: Record<string, unknown>,
): Record<string, unknown> {
  return {
    t: "device.call",
    call_id: "dcall_review",
    cap,
    action,
    args,
    bot_id: "bot_nimbus",
    turn_id: "turn_1",
  };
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
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  localStorage.clear();
});

// --- F1 / F6: the card shows the call ------------------------------------------------------

const OPTIONS = [
  { id: "allow_once", label: "Allow once" },
  { id: "always", label: "Always allow for this bot" },
  { id: "deny", label: "Deny" },
];

const CALLS = [
  {
    tool: "device.shell.run",
    cap: "device.shell",
    text: "Let Nimbus use Laptop's shell?",
    args: { device: "dev_laptop", command: "rm -rf build", timeout_s: 60 },
    detail: "rm -rf build",
  },
  {
    tool: "device.files.read",
    cap: "device.files",
    text: "Let Nimbus use Laptop's files?",
    args: { device: "dev_laptop", path: "Documents/notes.txt" },
    detail: "Documents/notes.txt",
  },
];

for (const item of CALLS) {
  red("WV-fix")(`the chat card shows the ${item.tool} call`, async () => {
    const harness = await startHarness({
      "messages.list": { messages: [], next_cursor: null },
      "agents.list": {
        agents: [{ id: "agent_1", title: "Nimbus", status: "waiting" }],
      },
      "pending.list": {
        pending: [
          {
            id: "pend_card",
            turn_id: "turn_1",
            agent_id: "agent_1",
            kind: "approval",
            tool_call_id: "call_1",
            name: item.tool,
            args: item.args,
            status: "waiting",
            card: {
              text: item.text,
              options: OPTIONS,
              device_id: "dev_laptop",
              cap: item.cap,
              risk: "high",
            },
          },
        ],
      },
    });
    const testing = await import("@testing-library/react");
    try {
      const Chat = await loadChat();
      const view = testing.render(createElement(Chat, { botId: "bot_nimbus" }));
      await testing.screen.findByText(item.text);
      for (const option of OPTIONS) {
        testing.screen.getByRole("button", { name: option.label });
      }
      expect(view.container.textContent).toContain(item.tool);
      expect(view.container.textContent).toContain(item.detail);
    } finally {
      testing.cleanup();
      harness.stop();
    }
  });
}

function fleetOverview(item: (typeof CALLS)[number]): Record<string, unknown> {
  const now = new Date().toISOString();
  return {
    as_of: now,
    days: [now.slice(0, 10)],
    kpis: [],
    bots: [],
    metrics: [],
    host: {
      as_of: now,
      version: "0.0.0",
      queued_jobs: 0,
      running_turns: 0,
      max_running_turns: 3,
      ollama: {
        configured: false,
        reachable: null,
        models: [],
        loaded: [],
        error: null,
        checked_at: null,
      },
    },
    upcoming: [],
    projection_7d_usd: 0,
    projection_unpriced: 0,
    waiting: [
      {
        id: "pend_card",
        kind: "approval",
        text: item.text,
        name: item.tool,
        args: item.args,
        options: OPTIONS,
        priority: "normal",
        due_by: null,
        blocking: true,
        bot_id: "bot_nimbus",
        bot_name: "Nimbus",
        agent_id: "agent_1",
        agent_title: "Clean up",
        turn_id: "turn_1",
        created_at: now,
      },
    ],
    finished: [],
    activity: [],
  };
}

for (const item of CALLS) {
  red("WV-fix")(
    `the Fleet dashboard shows the ${item.tool} card and answers with option_id`,
    async () => {
      const harness = await startHarness({
        "fleet.overview": fleetOverview(item),
        "pending.answer": { id: "pend_card", status: "resolved" },
      });
      const testing = await import("@testing-library/react");
      try {
        const Dashboard = await loadDashboard();
        testing.render(createElement(Dashboard));
        const row = (await testing.screen.findByText("Clean up")).closest("li");
        if (row === null) throw new Error("no waiting card");
        const card = testing.within(row);
        card.getByText(item.text);
        expect(row.textContent).toContain(item.tool);
        expect(row.textContent).toContain(item.detail);
        card.getByRole("button", { name: "Allow once" });
        card.getByRole("button", { name: "Deny" });
        expect(card.queryByRole("button", { name: "Approve" })).toBeNull();
        card.getByRole("button", { name: "Always allow for this bot" }).click();
        await testing.waitFor(() => {
          expect(
            requestParams(harness.requests, "pending.answer"),
          ).toHaveLength(1);
        });
        const [params] = requestParams(harness.requests, "pending.answer");
        expect(params?.pending_id).toBe("pend_card");
        expect(params?.option_id).toBe("always");
        expect(params).not.toHaveProperty("answer");
      } finally {
        testing.cleanup();
        harness.stop();
      }
    },
  );
}

// --- F5: notify falls back to the page banner ----------------------------------------------

/** A granted Notifications API; `refuse` makes the constructor throw, as on Android. */
function grantedNotifications(options: {
  maxActions?: number;
  refuse?: boolean;
}) {
  const shown = vi.fn();
  class NotificationStub {
    static permission = "granted";
    static requestPermission = vi.fn();
    static maxActions = options.maxActions;
    onclick: (() => void) | null = null;
    onclose: (() => void) | null = null;
    close = vi.fn();
    constructor(title: string) {
      if (options.refuse) throw new TypeError("Illegal constructor");
      shown(title);
    }
  }
  vi.stubGlobal("Notification", NotificationStub);
  return shown;
}

red("WV-fix")(
  "notify with actions uses the page banner without action support",
  async () => {
    const InUse = await loadComponent(
      "../../src/app/device/InUse.tsx",
      "InUse",
    );
    const device = await loadDevice();
    device.setCapEnabled("device.notify", true);
    const shown = grantedNotifications({});
    render(createElement(InUse as never));
    const pending = device.handleDeviceCall(
      deviceCall("device.notify", "send", {
        title: "Deploy?",
        body: "Ship it?",
        actions: ["Yes", "No"],
      }),
    );
    const dialog = await screen.findByRole("alertdialog");
    expect(dialog.textContent).toContain("Deploy?");
    fireEvent.click(screen.getByRole("button", { name: "No" }));
    expect(await pending).toMatchObject({ ok: true, data: { action: "No" } });
    expect(shown).not.toHaveBeenCalled();
  },
);

for (const actions of [undefined, ["Yes", "No"]]) {
  const label = actions === undefined ? "without" : "with";
  red("WV-fix")(
    `notify ${label} actions uses the page banner when new Notification throws`,
    async () => {
      const InUse = await loadComponent(
        "../../src/app/device/InUse.tsx",
        "InUse",
      );
      const device = await loadDevice();
      device.setCapEnabled("device.notify", true);
      grantedNotifications({ maxActions: 2, refuse: true });
      render(createElement(InUse as never));
      const pending = device.handleDeviceCall(
        deviceCall("device.notify", "send", {
          title: "Deploy?",
          body: "Ship it?",
          ...(actions === undefined ? {} : { actions }),
        }),
      );
      const dialog = await screen.findByRole("alertdialog");
      const button = dialog.querySelector("button");
      if (button === null) throw new Error("the banner has no button");
      const chosen = button.textContent;
      if (actions !== undefined) expect(chosen).toBe("Yes");
      fireEvent.click(button);
      expect(await pending).toMatchObject({
        ok: true,
        data: { action: chosen },
      });
    },
  );
}

// --- F7: a grant can be made from Details --------------------------------------------------

type Grant = {
  id: string;
  device_id: string;
  bot_id: string;
  cap: string;
  options: Record<string, unknown>;
  granted_at: string;
  revoked_at: null;
};

function pairedDevice(id: string, name: string, revoked: boolean) {
  return {
    id,
    name,
    platform: "web",
    scope: "member",
    caps: ["device.camera", "device.location"],
    created_at: "2026-11-01T09:00:00Z",
    last_seen: null,
    revoked_at: revoked ? "2026-11-02T09:00:00Z" : null,
  };
}

/** Render the Details section against a host that stores grants; `refuse` fails the grant. */
async function renderGrants(refuse = false): Promise<ReturnType<typeof vi.fn>> {
  const DeviceGrants = await loadComponent(
    "../../src/app/bots/DeviceGrants.tsx",
    "DeviceGrants",
  );
  const providerPath = "../../src/app/hosts/HostClient.tsx";
  const hooksPath = "../../src/client/hooks.ts";
  const { HostClientProvider } = (await import(providerPath)) as {
    HostClientProvider: (props: {
      client: HostClient;
      children?: ReactNode;
    }) => ReactNode;
  };
  const { createQueryClient } = (await import(hooksPath)) as {
    createQueryClient: () => import("@tanstack/react-query").QueryClient;
  };
  const grants: Grant[] = [];
  const call = vi.fn(
    async (method: string, params: Record<string, unknown>) => {
      if (method === "device_grants.list") return { grants: [...grants] };
      if (method === "devices.list") {
        return {
          devices: [
            pairedDevice("dev_phone", "Phone", false),
            pairedDevice("dev_old", "Old phone", true),
          ],
        };
      }
      if (method === "device_grants.grant") {
        if (refuse) throw new Error("device not found: dev_phone");
        const made: Grant = {
          id: `dgr_${grants.length}`,
          device_id: String(params.device_id),
          bot_id: String(params.bot_id),
          cap: String(params.cap),
          options: (params.options ?? {}) as Record<string, unknown>,
          granted_at: "2026-12-01T09:00:00Z",
          revoked_at: null,
        };
        grants.push(made);
        return made;
      }
      throw new Error(`unexpected ${method}`);
    },
  );
  const client = {
    call: call as unknown as HostClient["call"],
    onEvent: () => () => undefined,
    onTick: () => () => undefined,
  } as HostClient;
  render(
    <QueryClientProvider client={createQueryClient()}>
      <HostClientProvider client={client}>
        {createElement(DeviceGrants as never, { botId: "bot_nimbus" })}
      </HostClientProvider>
    </QueryClientProvider>,
  );
  await screen.findByText(/asks before it uses any of your devices/i);
  return call;
}

async function choose(cap: string): Promise<void> {
  const device = await screen.findByRole("combobox", { name: "Device" });
  await screen.findByRole("option", { name: "Phone" });
  fireEvent.change(device, { target: { value: "dev_phone" } });
  const capability = screen.getByRole("combobox", { name: "Capability" });
  fireEvent.change(capability, { target: { value: cap } });
  expect((capability as HTMLSelectElement).value).toBe(cap);
}

function granted(call: ReturnType<typeof vi.fn>): Record<string, unknown>[] {
  return call.mock.calls
    .filter(([method]) => method === "device_grants.grant")
    .map(([, params]) => params as Record<string, unknown>);
}

red("WV-fix")("Details grants precise location on a device", async () => {
  const call = await renderGrants();
  await choose("device.location");
  expect(screen.queryByRole("option", { name: "Old phone" })).toBeNull();
  fireEvent.click(screen.getByRole("checkbox", { name: "Precise location" }));
  fireEvent.click(screen.getByRole("button", { name: "Allow access" }));
  await waitFor(() => expect(granted(call)).toHaveLength(1));
  expect(granted(call)[0]).toMatchObject({
    device_id: "dev_phone",
    bot_id: "bot_nimbus",
    cap: "device.location",
    options: { precise: true },
  });
  expect(await screen.findByRole("button", { name: "Revoke" })).toBeTruthy();
  expect(screen.getByText(/\(precise\)/)).toBeTruthy();
});

red("WV-fix")("precise is offered and sent only for location", async () => {
  const call = await renderGrants();
  await choose("device.location");
  fireEvent.click(screen.getByRole("checkbox", { name: "Precise location" }));
  await choose("device.camera");
  expect(
    screen.queryByRole("checkbox", { name: "Precise location" }),
  ).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Allow access" }));
  await waitFor(() => expect(granted(call)).toHaveLength(1));
  const [params] = granted(call);
  expect(params).toMatchObject({
    device_id: "dev_phone",
    bot_id: "bot_nimbus",
    cap: "device.camera",
  });
  expect(params?.options ?? {}).toEqual({});
});

red("WV-fix")("a refused grant shows the host's error", async () => {
  await renderGrants(true);
  await choose("device.camera");
  fireEvent.click(screen.getByRole("button", { name: "Allow access" }));
  const alert = await screen.findByRole("alert");
  expect(alert.textContent).toContain("device not found");
});

// --- F12: PNG stills and blocked toggles ---------------------------------------------------

red("WV-fix")("a PNG still is uploaded as photo.png", async () => {
  const device = await loadDevice();
  device.setCapEnabled("device.camera", true);
  const track = { kind: "video", stop: vi.fn() };
  const stream = { getTracks: () => [track], getVideoTracks: () => [track] };
  vi.stubGlobal("navigator", {
    ...navigator,
    mediaDevices: { getUserMedia: vi.fn().mockResolvedValue(stream) },
  });
  const png = new Blob(["png"], { type: "image/png" });
  class Capture {
    takePhoto = vi.fn().mockResolvedValue(png);
  }
  vi.stubGlobal("ImageCapture", Capture);
  const upload = vi.fn().mockResolvedValue("att_png");
  const result = await device.handleDeviceCall(
    deviceCall("device.camera", "photo", {}),
    { upload },
  );
  expect(result.ok).toBe(true);
  expect(upload).toHaveBeenCalledWith(png, "photo.png");
});

red("WV-fix")(
  "a capability the browser blocked later cannot be switched On",
  async () => {
    const DeviceCaps = await loadComponent(
      "../../src/app/settings/DeviceCaps.tsx",
      "DeviceCaps",
    );
    const device = await loadDevice();
    let state = "granted";
    vi.stubGlobal("navigator", {
      ...navigator,
      mediaDevices: {
        getUserMedia: vi.fn().mockResolvedValue({ getTracks: () => [] }),
      },
      permissions: { query: vi.fn(async () => ({ state })) },
    });
    render(createElement(DeviceCaps as never));
    const checked = () =>
      screen
        .getByRole("switch", { name: "Camera" })
        .getAttribute("aria-checked");
    const flip = () =>
      fireEvent.click(screen.getByRole("switch", { name: "Camera" }));
    flip();
    await waitFor(() => expect(checked()).toBe("true"));
    flip();
    await waitFor(() => expect(checked()).toBe("false"));

    state = "denied";
    flip();
    expect((await screen.findByRole("alert")).textContent).toMatch(
      /blocked|denied/i,
    );
    expect(checked()).toBe("false");
    expect(device.isCapEnabled("device.camera")).toBe(false);
  },
);
