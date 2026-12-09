// @vitest-environment jsdom

import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import { type ComponentType, createElement } from "react";
import { afterEach, expect } from "vitest";
import { requestParams, startHarness } from "../chat/host.ts";
import { red } from "../support/red.ts";

async function iframe() {
  const path = "../../src/app/genui/McpAppFrame.tsx";
  const mod = (await import(path)) as {
    McpAppFrame: ComponentType<Record<string, unknown>>;
  };
  render(
    createElement(mod.McpAppFrame, {
      attachmentId: "fixture",
      surfaceId: "frame",
      title: "MCP app",
    }),
  );
  const element = await screen.findByTitle("MCP app");
  if (!(element instanceof HTMLIFrameElement))
    throw new Error("expected an iframe");
  return element;
}

afterEach(cleanup);
const test = red("W6");

test("iframe has sandbox without allow-same-origin", async () => {
  const element = await iframe();
  expect(element.getAttribute("src")).toBe("/apps/fixture");
  expect(new Set(element.getAttribute("sandbox")?.split(/\s+/))).toEqual(
    new Set(["allow-scripts", "allow-forms"]),
  );
});

test("bridge ignores unknown message types", async () => {
  const harness = await startHarness({ "ui.action": {} });
  try {
    const element = await iframe();
    const dispatch = (method: string, source: MessageEventSource | null) => {
      window.dispatchEvent(
        new MessageEvent("message", {
          data: {
            jsonrpc: "2.0",
            id: 1,
            method,
            params: { name: "refresh", arguments: { count: 2 } },
          },
          source,
          origin: "null",
        }),
      );
    };
    await act(async () => {
      dispatch("foreign/tool-call", element.contentWindow);
      dispatch("ui/tool-call", window);
      dispatch("ui/tool-call", element.contentWindow);
    });
    await waitFor(() => {
      expect(requestParams(harness.requests, "ui.action")).toEqual([
        expect.objectContaining({
          surface_id: "frame",
          action: "refresh",
          data: { count: 2 },
        }),
      ]);
    });
  } finally {
    harness.stop();
  }
});
