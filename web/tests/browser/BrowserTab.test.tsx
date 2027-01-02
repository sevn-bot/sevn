/**
 * Plan 0060 D5/D6: the Browser tab reopens its live view after a reconnect.
 */
import { act, cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";
import { BrowserTab } from "../../src/app/browser/BrowserTab.tsx";
import type { HostClient } from "../../src/client/connection.ts";
import { HostClientContext } from "../../src/client/hooks.ts";

afterEach(() => {
  cleanup();
});

test("browser tab reopens the view after reconnect with a fresh view id", async () => {
  const statuses: Array<(status: string) => void> = [];
  const calls: Array<{ method: string; params: Record<string, unknown> }> = [];
  let currentStatus = "connected";
  let opens = 0;
  const host = {
    call: vi.fn(async (method: string, params: Record<string, unknown>) => {
      calls.push({ method, params });
      if (method === "browser.view.open") {
        opens += 1;
        return { view_id: `view_${opens}`, assist: null };
      }
      return { closed: true };
    }),
    onTick: vi.fn(() => () => undefined),
    onScreencast: vi.fn(() => () => undefined),
    onStatus: vi.fn((handler: (status: string) => void) => {
      statuses.push(handler);
      handler(currentStatus);
      return () => undefined;
    }),
    onEvent: vi.fn(() => () => undefined),
    transcribe: vi.fn(),
    speak: vi.fn(),
  } as unknown as HostClient;

  render(
    <HostClientContext.Provider value={host}>
      <BrowserTab botId="bot_a" />
    </HostClientContext.Provider>,
  );

  await vi.waitFor(() =>
    expect(
      calls.filter((call) => call.method === "browser.view.open"),
    ).toHaveLength(1),
  );
  expect(screen.getByRole("region", { name: "Browser view" })).toBeTruthy();

  await act(async () => {
    currentStatus = "reconnecting";
    for (const handler of statuses) handler(currentStatus);
  });
  await act(async () => {
    currentStatus = "connected";
    for (const handler of statuses) handler(currentStatus);
  });

  await vi.waitFor(() =>
    expect(
      calls.filter((call) => call.method === "browser.view.open"),
    ).toHaveLength(2),
  );
  expect(calls.filter((call) => call.method === "browser.view.open")).toEqual([
    { method: "browser.view.open", params: { bot_id: "bot_a" } },
    { method: "browser.view.open", params: { bot_id: "bot_a" } },
  ]);
});

test("browser tab retries a null view until the browser starts", async () => {
  const calls: string[] = [];
  let opens = 0;
  const host = {
    call: vi.fn(async (method: string) => {
      calls.push(method);
      if (method === "browser.view.open") {
        opens += 1;
        return opens === 1
          ? { view_id: null, assist: null }
          : { view_id: "view_1", assist: null };
      }
      return {};
    }),
    onTick: vi.fn(() => () => undefined),
    onScreencast: vi.fn(() => () => undefined),
    onStatus: vi.fn((handler: (status: string) => void) => {
      handler("connected");
      return () => undefined;
    }),
    onEvent: vi.fn(() => () => undefined),
    transcribe: vi.fn(),
    speak: vi.fn(),
  } as unknown as HostClient;

  const view = render(
    <HostClientContext.Provider value={host}>
      <BrowserTab botId="bot_a" />
    </HostClientContext.Provider>,
  );
  try {
    await vi.waitFor(
      () =>
        expect(
          calls.filter((method) => method === "browser.view.open"),
        ).toHaveLength(2),
      { timeout: 3000 },
    );
  } finally {
    view.unmount();
  }
});

test("browser tab reopens the view when an assist opens on another tab", async () => {
  let ticks: ((data: Record<string, unknown>) => void) | undefined;
  let opens = 0;
  const host = {
    call: vi.fn(async (method: string) => {
      if (method === "browser.view.open") {
        opens += 1;
        return { view_id: `view_${opens}`, assist: null };
      }
      return {};
    }),
    onTick: vi.fn(
      (_kind: string, handler: (data: Record<string, unknown>) => void) => {
        ticks = handler;
        return () => undefined;
      },
    ),
    onScreencast: vi.fn(() => () => undefined),
    onStatus: vi.fn((handler: (status: string) => void) => {
      handler("connected");
      return () => undefined;
    }),
    onEvent: vi.fn(() => () => undefined),
    transcribe: vi.fn(),
    speak: vi.fn(),
  } as unknown as HostClient;
  const view = render(
    <HostClientContext.Provider value={host}>
      <BrowserTab botId="bot_a" />
    </HostClientContext.Provider>,
  );
  try {
    await vi.waitFor(() => expect(opens).toBe(1));
    await act(async () => {
      ticks?.({
        bot_id: "bot_a",
        assist_id: "asst_1",
        reason: "Log in",
        open: true,
      });
    });
    await vi.waitFor(() => expect(opens).toBe(2));
  } finally {
    view.unmount();
  }
});
