/**
 * Plan 0060 D6: the browser assist card opens the live view.
 *
 * `browser.assist` waits for **Done**, not for a `ui.action`. An action sent from its card
 * would queue a job for the bot, so the button only shows the right panel's Browser tab.
 * The host names these surfaces `browser-assist-<assist_id>`; every other AssistCard keeps
 * the computer action.
 */
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { A2UISurface } from "../../src/app/genui/A2UISurface.tsx";
import { RightPanel } from "../../src/app/shell/RightPanel.tsx";
import { Shell } from "../../src/app/shell/Shell.tsx";
import { type Harness, requestParams, startHarness } from "../chat/host.ts";

const route = "/bots/bot_a";
const catalogId = "https://sevn.bot/a2ui/catalog.json";
const prompt = "Log in to the fixture";
let harness: Harness;

beforeEach(async () => {
  vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue(null);
  harness = await startHarness({
    "browser.view.open": { view_id: null, assist: null },
    "ui.action": { status: "accepted" },
    "system.info": {
      caps: {
        panel_methods: [
          "screen.sources",
          "screen.open",
          "screen.control",
          "screen.close",
          "screen.snapshot",
          "screen.input",
          "screen.stop_bot",
        ],
      },
    },
    "bots.get": {
      id: "bot_a",
      name: "Alpha",
      browser_enabled: true,
    },
    "screen.sources": {
      sources: [
        { source: "host", available: true, status: "available", control: true },
        {
          source: "browser",
          available: true,
          status: "available",
          control: true,
        },
      ],
    },
  });
});

afterEach(() => {
  cleanup();
  harness.stop();
  localStorage.clear();
  vi.restoreAllMocks();
});

/** The app's layout: the conversation holds the card, the right panel holds the tabs. */
function mount(surfaceId: string): void {
  const messages = [
    {
      version: "v0.9",
      createSurface: { surfaceId, catalogId },
    },
    {
      version: "v0.9",
      updateComponents: {
        surfaceId,
        components: [{ id: "root", component: "sevn.AssistCard", prompt }],
      },
    },
  ];
  render(
    <Shell
      path={route}
      sidebar={<nav aria-label="Fleet">Navigation</nav>}
      panel={<RightPanel botId="bot_a" agentId={null} />}
    >
      <A2UISurface surfaceId={surfaceId} messages={messages} />
    </Shell>,
  );
}

function rightPanel(): HTMLElement | null {
  return screen.queryByRole("complementary", { name: "Right panel" });
}

test.each([
  { state: "open", visible: true },
  { state: "closed", visible: false },
])(
  "browser assist card opens the Computer browser source when the panel is $state",
  async ({ state, visible }) => {
    localStorage.setItem(`sevn.right-panel:${route}`, state);
    mount("browser-assist-asst_1");
    const button = await screen.findByRole("button", {
      name: "Open browser view",
    });
    expect(screen.getByText(prompt)).toBeTruthy();
    expect(
      screen.queryByRole("button", { name: /computer panel/i }),
    ).toBeNull();
    expect(rightPanel() !== null).toBe(visible);
    expect(screen.queryByRole("region", { name: "Browser view" })).toBeNull();

    fireEvent.click(button);

    // Role queries skip hidden content, so this also proves that the panel is showing.
    await screen.findByRole("region", { name: "Browser view" });
    expect(rightPanel()).not.toBeNull();
    expect(
      screen
        .getByRole("tab", { name: "Computer" })
        .getAttribute("aria-selected"),
    ).toBe("true");
    await waitFor(() =>
      expect(
        screen
          .getByRole("button", { name: "Browser" })
          .getAttribute("aria-pressed"),
      ).toBe("true"),
    );
    // The tab's own request left after the click on the same socket, so an action sent by the
    // click would have arrived before it.
    await waitFor(() =>
      expect(requestParams(harness.requests, "browser.view.open")).toHaveLength(
        1,
      ),
    );
    expect(requestParams(harness.requests, "ui.action")).toEqual([]);
  },
);

test("other assist cards keep the computer action and leave the panel alone", async () => {
  localStorage.setItem(`sevn.right-panel:${route}`, "closed");
  mount("p5-assist");
  const button = await screen.findByRole("button", {
    name: "Open Computer panel",
  });
  expect(
    screen.queryByRole("button", { name: "Open browser view" }),
  ).toBeNull();

  fireEvent.click(button);

  await waitFor(() =>
    expect(requestParams(harness.requests, "ui.action")).toEqual([
      expect.objectContaining({
        surface_id: "p5-assist",
        action: "open_computer",
      }),
    ]),
  );
  expect(rightPanel()).toBeNull();
});

test("a repeated browser-assist event switches the panel back from Host", async () => {
  localStorage.setItem(`sevn.right-panel:${route}`, "open");
  mount("browser-assist-asst_1");
  fireEvent.click(
    await screen.findByRole("button", { name: "Open browser view" }),
  );
  await waitFor(() =>
    expect(
      screen
        .getByRole("button", { name: "Browser" })
        .getAttribute("aria-pressed"),
    ).toBe("true"),
  );
  fireEvent.click(screen.getByRole("button", { name: "Host" }));
  await waitFor(() =>
    expect(
      screen.getByRole("button", { name: "Host" }).getAttribute("aria-pressed"),
    ).toBe("true"),
  );
  const { openBrowserView } = await import("../../src/app/browser/openView.ts");
  await act(async () => {
    openBrowserView();
  });
  await waitFor(() =>
    expect(
      screen
        .getByRole("button", { name: "Browser" })
        .getAttribute("aria-pressed"),
    ).toBe("true"),
  );
});

test("a host without the Computer panel still shows the bot's browser", async () => {
  harness.stop();
  harness = await startHarness({
    "browser.view.open": { view_id: null, assist: null },
    "system.info": { caps: { panel_methods: ["browser.view.open"] } },
    "bots.get": { id: "bot_a", name: "Alpha", browser_enabled: true },
  });
  localStorage.setItem(`sevn.right-panel:${route}`, "open");
  mount("browser-assist-asst_1");
  fireEvent.click(
    await screen.findByRole("button", { name: "Open browser view" }),
  );
  const tab = await screen.findByRole("tab", { name: "Browser" });
  await waitFor(() => expect(tab.getAttribute("aria-selected")).toBe("true"));
  expect(screen.queryByRole("tab", { name: "Computer" })).toBeNull();
  await waitFor(() =>
    expect(
      requestParams(harness.requests, "browser.view.open").length,
    ).toBeGreaterThan(0),
  );
});
