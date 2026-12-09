// @vitest-environment jsdom

import { readdirSync, readFileSync } from "node:fs";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { type ComponentType, createElement } from "react";
import { afterEach, expect } from "vitest";
import { requestParams, startHarness } from "../chat/host.ts";
import { red } from "../support/red.ts";

type SurfaceProps = {
  surfaceId: string;
  messages: Record<string, unknown>[];
};

const formFile = "p1-form.json";
const spike = new URL("../../../spikes/0004-a2ui/payloads/", import.meta.url);
const golden = new URL("../../../contracts/a2ui/golden/", import.meta.url);

function readMessages(
  name: string,
  directory = spike,
): SurfaceProps["messages"] {
  const payload = JSON.parse(
    readFileSync(new URL(name, directory), "utf8"),
  ) as SurfaceProps;
  return payload.messages;
}

async function surface(): Promise<ComponentType<SurfaceProps>> {
  const path = "../../src/app/genui/A2UISurface.tsx";
  const mod = (await import(path)) as {
    A2UISurface: ComponentType<SurfaceProps>;
  };
  return mod.A2UISurface;
}

afterEach(cleanup);
const test = red("W3");

test("renders catalog components", async () => {
  render(
    createElement(await surface(), {
      surfaceId: "p1-form",
      messages: readMessages(formFile),
    }),
  );
  await screen.findByRole("textbox", { name: "Email" });
  expect(screen.getByRole("button", { name: "Submit" })).toBeTruthy();
  expect(screen.getByText("Daily")).toBeTruthy();
});

test("applies incremental update", async () => {
  const payload = readMessages(formFile);
  const props = { surfaceId: "p1-form", messages: payload };
  const Surface = await surface();
  const view = render(createElement(Surface, props));
  await screen.findByRole("textbox", { name: "Email" });
  const update = {
    version: "v0.9",
    updateComponents: {
      surfaceId: "p1-form",
      components: [
        {
          id: "email",
          component: "TextField",
          label: "Work email",
          value: { path: "/email" },
        },
      ],
    },
  };
  view.rerender(
    createElement(Surface, { ...props, messages: [...payload, update] }),
  );
  await screen.findByRole("textbox", { name: "Work email" });
  expect(screen.queryByRole("textbox", { name: "Email" })).toBeNull();
});

test("submit sends ui.action", async () => {
  const harness = await startHarness({ "ui.action": { status: "accepted" } });
  try {
    render(
      createElement(await surface(), {
        surfaceId: "p1-form",
        messages: readMessages(formFile),
      }),
    );
    fireEvent.change(await screen.findByRole("textbox", { name: "Email" }), {
      target: { value: "fixture@example.test" },
    });
    fireEvent.click(await screen.findByRole("button", { name: "Submit" }));
    await waitFor(() => {
      expect(requestParams(harness.requests, "ui.action")).toEqual([
        expect.objectContaining({
          surface_id: "p1-form",
          action: "submit",
          data: expect.objectContaining({ email: "fixture@example.test" }),
        }),
      ]);
    });
  } finally {
    harness.stop();
  }
});

test("unknown component shows fallback", async () => {
  const messages = [
    readMessages(formFile)[0],
    {
      version: "v0.9",
      updateComponents: {
        surfaceId: "p1-form",
        components: [
          {
            id: "root",
            component: "UnregisteredCard",
          },
        ],
      },
    },
  ];
  render(createElement(await surface(), { surfaceId: "p1-form", messages }));
  await screen.findByText(/(?:unsupported|unknown).*UnregisteredCard/i);
});

test("bot creation review card edits and approves", async () => {
  const harness = await startHarness({ "ui.action": { status: "accepted" } });
  try {
    const path = "../../src/app/genui/catalog/ApprovalCard.tsx";
    const mod = (await import(path)) as {
      ApprovalCard: ComponentType<Record<string, unknown>>;
    };
    render(
      createElement(mod.ApprovalCard, {
        surfaceId: "new-bot",
        profile: {
          name: "Proposed",
          title: "Assistant",
          scope: "Tasks",
          runtime: "pydantic_ai",
          model: "local",
          skills: [],
        },
      }),
    );
    fireEvent.change(await screen.findByRole("textbox", { name: "Name" }), {
      target: { value: "Revised" },
    });
    fireEvent.click(await screen.findByRole("button", { name: "Approve" }));
    await waitFor(() => {
      expect(requestParams(harness.requests, "ui.action")).toEqual([
        expect.objectContaining({
          surface_id: "new-bot",
          action: "approve",
          data: expect.objectContaining({ name: "Revised" }),
        }),
      ]);
    });
  } finally {
    harness.stop();
  }
});

test("every golden payload renders without fallback", async () => {
  const names = readdirSync(golden).filter((name) =>
    /^p[1-5]-.*\.json$/.test(name),
  );
  expect(names).toHaveLength(5);
  const Surface = await surface();
  for (const name of names) {
    const id = name.replace(/\.json$/, "");
    const view = render(
      createElement(Surface, {
        surfaceId: id,
        messages: readMessages(name, golden),
      }),
    );
    await waitFor(() =>
      expect(view.container.textContent?.trim().length).toBeGreaterThan(0),
    );
    expect(view.container.textContent).not.toMatch(
      /unknown component|unsupported/i,
    );
    view.unmount();
  }
});
