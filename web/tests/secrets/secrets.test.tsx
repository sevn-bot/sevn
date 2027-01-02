// @vitest-environment jsdom

import { randomBytes } from "node:crypto";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { type ComponentType, createElement } from "react";
import { afterEach, expect, test, vi } from "vitest";
import { requestParams, startHarness } from "../chat/host.ts";

type Component = ComponentType<Record<string, unknown>>;
const metadata = {
  requestId: "fixture-request",
  label: "Demo key",
  name: "demo-key",
  status: "pending",
};
const submitted = {
  request_id: "fixture-request",
  name: "demo-key",
  status: "saved",
};

async function component(path: string, name: string): Promise<Component> {
  const mod = (await import(path)) as Record<string, Component>;
  return mod[name];
}

async function secretField() {
  const Card = await component(
    "../../src/app/secrets/SecretFieldCard.tsx",
    "SecretFieldCard",
  );
  const view = render(createElement(Card, metadata));
  const input = await screen.findByLabelText("Demo key");
  if (!(input instanceof HTMLInputElement))
    throw new Error("expected secret input");
  return { input, view };
}

afterEach(cleanup);

test("secret field is a password input and Save sends secret.submit", async () => {
  const harness = await startHarness({ "secret.submit": submitted });
  try {
    const value = randomBytes(24).toString("base64url");
    const { input } = await secretField();
    expect(input.type).toBe("password");
    expect(input.autocomplete).toBe("off");
    expect(
      screen.getByText("Stored securely, never shown to your bot"),
    ).toBeTruthy();
    fireEvent.change(input, { target: { value } });
    fireEvent.click(screen.getByRole("button", { name: "Save securely" }));
    await waitFor(() => {
      const requests = requestParams(harness.requests, "secret.submit");
      expect(
        requests.length === 1 &&
          requests[0]?.request_id === "fixture-request" &&
          requests[0]?.value === value,
      ).toBe(true);
    });
    expect(
      harness.requests.every(
        (frame) =>
          frame.m === "secret.submit" || !JSON.stringify(frame).includes(value),
      ),
    ).toBe(true);
  } finally {
    harness.stop();
  }
});

test("value cleared from memory after submit", async () => {
  const harness = await startHarness({ "secret.submit": submitted });
  try {
    const value = randomBytes(24).toString("base64url");
    const { input, view } = await secretField();
    fireEvent.change(input, { target: { value } });
    fireEvent.click(screen.getByRole("button", { name: "Save securely" }));
    await screen.findByRole("button", { name: "Replace" });
    expect(input.value).toBe("");
    for (const storage of [localStorage, sessionStorage]) {
      const stored = Array.from({ length: storage.length }, (_, index) => {
        const key = storage.key(index) ?? "";
        return `${key}:${storage.getItem(key)}`;
      }).join("\n");
      expect(stored.includes(value)).toBe(false);
    }
    view.unmount();
    expect(input.value).toBe("");
  } finally {
    harness.stop();
  }
});

test("saved state shows name and Replace/Remove", async () => {
  const Card = await component(
    "../../src/app/secrets/SecretFieldCard.tsx",
    "SecretFieldCard",
  );
  render(createElement(Card, { ...metadata, status: "saved" }));
  await screen.findByText("demo-key");
  expect(screen.getByRole("button", { name: "Replace" })).toBeTruthy();
  expect(screen.getByRole("button", { name: "Remove" })).toBeTruthy();
  expect(screen.queryByLabelText("Demo key")).toBeNull();
});

test("paste guard intercepts key-like text", async () => {
  const Guard = await component(
    "../../src/app/secrets/PasteGuard.tsx",
    "PasteGuard",
  );
  const onSend = vi.fn();
  const onMove = vi.fn();
  const text = `sk-${randomBytes(32).toString("hex")}`;
  const view = render(createElement(Guard, { text, onSend, onMove }));
  await screen.findByText(/This looks like a key/i);
  expect(onSend).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "Move" }));
  expect(onMove).toHaveBeenCalledTimes(1);
  expect(onSend).not.toHaveBeenCalled();
  view.unmount();
  render(createElement(Guard, { text, onSend, onMove }));
  fireEvent.click(await screen.findByRole("button", { name: "Send anyway" }));
  expect(onSend).toHaveBeenCalledTimes(1);
});

test("settings lists names only", async () => {
  const harness = await startHarness({
    "secrets.list": {
      secrets: [
        {
          name: "demo-key",
          scope: "host",
          kind: "api_key",
          used_by: [],
          last_used_at: null,
        },
      ],
    },
  });
  try {
    const Settings = await component(
      "../../src/app/secrets/SecretsSettings.tsx",
      "SecretsSettings",
    );
    render(createElement(Settings));
    await screen.findByText("demo-key");
    expect(
      screen.queryByRole("button", { name: /show|reveal|copy.*value/i }),
    ).toBeNull();
    expect(requestParams(harness.requests, "secrets.list")).toHaveLength(1);
  } finally {
    harness.stop();
  }
});

test("signin card shows code and link and completes", async () => {
  const Card = await component(
    "../../src/app/chat/SignInCard.tsx",
    "SignInCard",
  );
  const props = {
    runtime: "codex",
    url: "https://example.test/device",
    code: "FIXTURE-A1",
    status: "pending",
  };
  const view = render(createElement(Card, props));
  await screen.findByText("FIXTURE-A1");
  expect(screen.getByRole("link").getAttribute("href")).toBe(props.url);
  view.rerender(createElement(Card, { ...props, status: "complete" }));
  await screen.findByText(/signed in/i);
  expect(screen.queryByText("FIXTURE-A1")).toBeNull();
});

test("runtime sign-in shows terminal choices and keeps terminal choices separate from browser flows", async () => {
  const harness = await startHarness({
    "secrets.list": { secrets: [] },
    "runtime.signin": {
      request_id: "fixture-signin",
      runtime: "codex",
      status: "failed",
    },
  });
  try {
    const Settings = await component(
      "../../src/app/secrets/SecretsSettings.tsx",
      "SecretsSettings",
    );
    render(createElement(Settings));
    const chooser = screen.getByLabelText("Runtime");
    for (const [provider, command] of [["claude", "claude auth login"]]) {
      fireEvent.change(chooser, { target: { value: provider } });
      expect(screen.getByText(command)).toBeTruthy();
      expect(
        screen.queryByRole("button", { name: "Sign in to Codex" }),
      ).toBeNull();
    }
    expect(requestParams(harness.requests, "runtime.signin")).toHaveLength(0);
    fireEvent.change(chooser, { target: { value: "opencode" } });
    expect(screen.getByText("opencode auth login")).toBeTruthy();
    fireEvent.click(
      screen.getByRole("button", { name: "Sign in to OpenAI for OpenCode" }),
    );
    await waitFor(() =>
      expect(requestParams(harness.requests, "runtime.signin")).toEqual([
        expect.objectContaining({ runtime: "opencode" }),
      ]),
    );
    fireEvent.change(chooser, { target: { value: "cursor-agent" } });
    expect(
      screen.getByText("NO_OPEN_BROWSER=1 cursor-agent login"),
    ).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Sign in to Cursor" }));
    await waitFor(() =>
      expect(requestParams(harness.requests, "runtime.signin")).toEqual([
        expect.objectContaining({ runtime: "opencode" }),
        expect.objectContaining({ runtime: "cursor-agent" }),
      ]),
    );
    fireEvent.change(chooser, { target: { value: "codex" } });
    fireEvent.click(screen.getByRole("button", { name: "Sign in to Codex" }));
    await waitFor(() =>
      expect(requestParams(harness.requests, "runtime.signin")).toEqual([
        expect.objectContaining({ runtime: "opencode" }),
        expect.objectContaining({ runtime: "cursor-agent" }),
        expect.objectContaining({ runtime: "codex" }),
      ]),
    );
  } finally {
    harness.stop();
  }
});
