/**
 * Device-side UX on the web (plan 0085 D3, D6, D7).
 *
 * Pinned components:
 * - `web/src/app/settings/DeviceCaps.tsx` exports `DeviceCaps` (no required props): one
 *   switch (role `switch` or `checkbox`) per web capability, named Camera, Location,
 *   Notifications, Files. Turning one on the first time asks the OS permission once
 *   (camera: `getUserMedia`, location: `getCurrentPosition`, notifications:
 *   `Notification.requestPermission`, files: nothing). A refused prompt leaves it off and says
 *   so. State persists (localStorage) and goes through `setCapEnabled` / `onCapsChange`.
 * - `web/src/app/device/InUse.tsx` exports `InUse` (no required props): a `status` banner
 *   naming the capability while `deviceActivity` has a call, and the page-banner fallback for
 *   `device.notify` when the Notifications API is missing (iOS Safari outside an installed
 *   web app): an `alertdialog` with the title, body and one button per action.
 * - `web/src/app/bots/DeviceGrants.tsx` exports `DeviceGrants({ botId })` for the Details tab:
 *   `device_grants.list({ bot_id })`, device names from `devices.list`, and a Revoke button
 *   that calls `device_grants.revoke({ id })`.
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
import { loadComponent } from "../support/components.ts";
import { red } from "../support/red.ts";

type DeviceModule = {
  isCapEnabled: (cap: string) => boolean;
  setCapEnabled: (cap: string, on: boolean) => void;
  onCapsChange: (fn: (caps: string[]) => void) => () => void;
  handleDeviceCall: (
    call: Record<string, unknown>,
    env?: { upload?: (blob: Blob, name: string) => Promise<string> },
  ) => Promise<{
    ok: boolean;
    data?: Record<string, unknown>;
    error?: { code: string; data?: { reason?: string } };
  }>;
};

const devicePath = "../../src/client/device/index.ts";
const capsPath = "../../src/app/settings/DeviceCaps.tsx";
const inUsePath = "../../src/app/device/InUse.tsx";
const grantsPath = "../../src/app/bots/DeviceGrants.tsx";
// Loaded after `vi.resetModules()`, like the component, so they share one context instance.
const hostClientPath = "../../src/app/hosts/HostClient.tsx";
const hooksPath = "../../src/client/hooks.ts";

async function loadDevice(): Promise<DeviceModule> {
  return (await import(devicePath)) as DeviceModule;
}

function toggle(name: RegExp): HTMLElement {
  return (
    screen.queryByRole("switch", { name }) ??
    screen.getByRole("checkbox", { name })
  );
}

function isOn(element: HTMLElement): boolean {
  return (
    element.getAttribute("aria-checked") === "true" ||
    (element as HTMLInputElement).checked === true
  );
}

function stubCamera(getUserMedia: ReturnType<typeof vi.fn>): void {
  vi.stubGlobal("navigator", { ...navigator, mediaDevices: { getUserMedia } });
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

red("W4")(
  "turning Camera on asks the OS permission once and is remembered",
  async () => {
    const DeviceCaps = await loadComponent(capsPath, "DeviceCaps");
    const device = await loadDevice();
    const stop = vi.fn();
    const getUserMedia = vi
      .fn()
      .mockResolvedValue({ getTracks: () => [{ kind: "video", stop }] });
    stubCamera(getUserMedia);
    const changes = vi.fn();
    device.onCapsChange(changes);
    const view = render(createElement(DeviceCaps as never));
    const cameraSwitch = toggle(/camera/i);
    expect(isOn(cameraSwitch)).toBe(false);

    fireEvent.click(cameraSwitch);
    await waitFor(() => expect(isOn(toggle(/camera/i))).toBe(true));
    expect(getUserMedia).toHaveBeenCalledOnce();
    expect(stop).toHaveBeenCalled();
    expect(device.isCapEnabled("device.camera")).toBe(true);
    await waitFor(() =>
      expect(changes).toHaveBeenLastCalledWith(
        expect.arrayContaining(["device.camera"]),
      ),
    );

    fireEvent.click(toggle(/camera/i));
    await waitFor(() => expect(isOn(toggle(/camera/i))).toBe(false));
    expect(device.isCapEnabled("device.camera")).toBe(false);
    fireEvent.click(toggle(/camera/i));
    await waitFor(() => expect(isOn(toggle(/camera/i))).toBe(true));
    expect(getUserMedia).toHaveBeenCalledOnce();

    view.unmount();
    render(createElement(DeviceCaps as never));
    expect(isOn(toggle(/camera/i))).toBe(true);
  },
);

red("W4")("a refused camera prompt leaves the toggle off", async () => {
  const DeviceCaps = await loadComponent(capsPath, "DeviceCaps");
  const device = await loadDevice();
  stubCamera(
    vi.fn().mockRejectedValue(new DOMException("blocked", "NotAllowedError")),
  );
  render(createElement(DeviceCaps as never));
  fireEvent.click(toggle(/camera/i));
  expect(await screen.findByText(/blocked|denied/i)).toBeTruthy();
  expect(isOn(toggle(/camera/i))).toBe(false);
  expect(device.isCapEnabled("device.camera")).toBe(false);
});

red("W4")(
  "Location, Notifications and Files ask their own permission once",
  async () => {
    const DeviceCaps = await loadComponent(capsPath, "DeviceCaps");
    const device = await loadDevice();
    const getCurrentPosition = vi.fn((ok: (position: unknown) => void) =>
      ok({ coords: { latitude: 1, longitude: 2, accuracy: 3 }, timestamp: 0 }),
    );
    const getUserMedia = vi.fn();
    vi.stubGlobal("navigator", {
      ...navigator,
      geolocation: { getCurrentPosition },
      mediaDevices: { getUserMedia },
    });
    const notificationStub = {
      permission: "default",
      requestPermission: vi.fn(),
    };
    const requestPermission = notificationStub.requestPermission;
    requestPermission.mockImplementation(async () => {
      notificationStub.permission = "granted";
      return "granted";
    });
    vi.stubGlobal("Notification", notificationStub);
    render(createElement(DeviceCaps as never));

    for (const name of [/location/i, /notifications/i, /files/i]) {
      fireEvent.click(toggle(name));
      await waitFor(() => expect(isOn(toggle(name))).toBe(true));
      fireEvent.click(toggle(name));
      await waitFor(() => expect(isOn(toggle(name))).toBe(false));
      fireEvent.click(toggle(name));
      await waitFor(() => expect(isOn(toggle(name))).toBe(true));
    }
    expect(getCurrentPosition).toHaveBeenCalledOnce();
    expect(requestPermission).toHaveBeenCalledOnce();
    expect(getUserMedia).not.toHaveBeenCalled();
    expect(device.isCapEnabled("device.files")).toBe(true);
  },
);

red("W4")(
  "Notifications can be turned on without the Notifications API (page banner)",
  async () => {
    const DeviceCaps = await loadComponent(capsPath, "DeviceCaps");
    const device = await loadDevice();
    vi.stubGlobal("Notification", undefined);
    render(createElement(DeviceCaps as never));
    fireEvent.click(toggle(/notifications/i));
    await waitFor(() => expect(isOn(toggle(/notifications/i))).toBe(true));
    expect(device.isCapEnabled("device.notify")).toBe(true);
  },
);

red("W4")("the in-use banner shows while a call runs", async () => {
  const InUse = await loadComponent(inUsePath, "InUse");
  const device = await loadDevice();
  device.setCapEnabled("device.camera", true);
  let release: (stream: unknown) => void = () => undefined;
  const track = { kind: "video", stop: vi.fn() };
  stubCamera(
    vi.fn(
      () =>
        new Promise((resolve) => {
          release = resolve;
        }),
    ),
  );
  vi.stubGlobal(
    "ImageCapture",
    class {
      takePhoto = vi.fn().mockResolvedValue(new Blob(["jpeg"]));
    },
  );
  render(createElement(InUse as never));
  expect(screen.queryByRole("status")).toBeNull();
  const pending = device.handleDeviceCall(
    {
      t: "device.call",
      call_id: "dcall_banner",
      cap: "device.camera",
      action: "photo",
      args: {},
      bot_id: "bot_fixture",
      turn_id: "turn_fixture",
    },
    { upload: vi.fn().mockResolvedValue("att_1") },
  );
  const banner = await screen.findByRole("status");
  expect(banner.textContent ?? "").toMatch(/camera/i);
  release({ getTracks: () => [track], getVideoTracks: () => [track] });
  await pending;
  await waitFor(() => expect(screen.queryByRole("status")).toBeNull());
});

red("W4")(
  "without the Notifications API, notify.send shows a page banner with actions",
  async () => {
    const InUse = await loadComponent(inUsePath, "InUse");
    const device = await loadDevice();
    device.setCapEnabled("device.notify", true);
    vi.stubGlobal("Notification", undefined);
    render(createElement(InUse as never));
    const pending = device.handleDeviceCall({
      t: "device.call",
      call_id: "dcall_notify",
      cap: "device.notify",
      action: "send",
      args: { title: "Lunch", body: "Order now?", actions: ["Yes", "Later"] },
      bot_id: "bot_fixture",
      turn_id: "turn_fixture",
    });
    const dialog = await screen.findByRole("alertdialog");
    expect(dialog.textContent ?? "").toContain("Lunch");
    expect(dialog.textContent ?? "").toContain("Order now?");
    expect(screen.getByRole("button", { name: "Later" })).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Yes" }));
    expect(await pending).toMatchObject({ ok: true, data: { action: "Yes" } });
    await waitFor(() => expect(screen.queryByRole("alertdialog")).toBeNull());
  },
);

function hostClient(call: ReturnType<typeof vi.fn>): HostClient {
  return {
    call: call as HostClient["call"],
    onEvent: () => () => undefined,
    onTick: () => () => undefined,
  } as HostClient;
}

red("W4")(
  "the Details tab lists a bot's device grants and revokes one",
  async () => {
    const DeviceGrants = await loadComponent(grantsPath, "DeviceGrants");
    const { HostClientProvider } = (await import(hostClientPath)) as {
      HostClientProvider: (props: {
        client: HostClient;
        children?: ReactNode;
      }) => ReactNode;
    };
    const { createQueryClient } = (await import(hooksPath)) as {
      createQueryClient: () => import("@tanstack/react-query").QueryClient;
    };
    const grant = {
      id: "dgr_camera",
      device_id: "dev_phone",
      bot_id: "bot_active",
      cap: "device.camera",
      options: {},
      granted_at: "2026-12-01T09:00:00Z",
      revoked_at: null,
    };
    let revoked = false;
    const call = vi.fn(async (method: string) => {
      if (method === "device_grants.list") {
        return { grants: revoked ? [] : [grant] };
      }
      if (method === "devices.list") {
        return {
          devices: [
            {
              id: "dev_phone",
              name: "Phone",
              platform: "web",
              scope: "member",
              caps: ["device.camera"],
              created_at: "2026-11-01T09:00:00Z",
              last_seen: null,
              revoked_at: null,
            },
          ],
        };
      }
      if (method === "device_grants.revoke") {
        revoked = true;
        return { ...grant, revoked_at: "2026-12-02T09:00:00Z" };
      }
      throw new Error(`unexpected ${method}`);
    });
    render(
      <QueryClientProvider client={createQueryClient()}>
        <HostClientProvider client={hostClient(call)}>
          {createElement(DeviceGrants as never, { botId: "bot_active" })}
        </HostClientProvider>
      </QueryClientProvider>,
    );
    expect(await screen.findByText(/Phone/)).toBeTruthy();
    expect(screen.getByText(/camera/i)).toBeTruthy();
    expect(call).toHaveBeenCalledWith("device_grants.list", {
      bot_id: "bot_active",
    });
    fireEvent.click(screen.getByRole("button", { name: /revoke/i }));
    await waitFor(() =>
      expect(call).toHaveBeenCalledWith(
        "device_grants.revoke",
        expect.objectContaining({ id: "dgr_camera" }),
      ),
    );
    await waitFor(() => expect(screen.queryByText(/Phone/)).toBeNull());
  },
);
