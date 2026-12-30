/**
 * Plan 0075 W4: the Computer panel.
 *
 * Tabs Details · Library · Computer; while collapsed a thumbnail polls
 * `screen.snapshot`, expanding starts the video track via `screen.open`.
 * Take control sends normalized input; bot activity shows Stop bot; missing
 * Screen Recording permission shows the permissions guide.
 */
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
} from "@testing-library/react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

beforeEach(() => {
  vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue(null);
  vi.spyOn(HTMLDivElement.prototype, "getBoundingClientRect").mockReturnValue({
    left: 0,
    top: 0,
    right: 640,
    bottom: 400,
    width: 640,
    height: 400,
    x: 0,
    y: 0,
    toJSON: () => ({}),
  });
  vi.spyOn(HTMLMediaElement.prototype, "play").mockResolvedValue(undefined);
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

type EventHandler = (event: {
  s: number;
  k: string;
  d: Record<string, unknown>;
}) => void;

type HostShape = {
  call: (method: string, params: Record<string, unknown>) => Promise<unknown>;
  onEvent: (handler: EventHandler) => () => void;
  onScreencast: (handler: (frame: unknown) => void) => () => void;
  onScreenVideo?: (handler: (stream: MediaStream | null) => void) => () => void;
  enableScreenVideo?: () => Promise<void>;
  onStatus: (handler: (status: string) => void) => () => void;
  onTick: (
    kind: string,
    handler: (data: Record<string, unknown>) => void,
  ) => () => void;
  transcribe: () => Promise<unknown>;
  speak: () => Promise<unknown>;
};

const SOURCES = {
  sources: [
    {
      source: "host",
      available: true,
      status: "available",
      control: true,
    },
    {
      source: "browser",
      available: true,
      status: "available",
      control: true,
    },
  ],
};

const PANEL_METHODS = [
  "files.list",
  "files.read",
  "screen.sources",
  "screen.open",
  "screen.control",
  "screen.close",
  "screen.snapshot",
  "screen.input",
  "screen.stop_bot",
];

function fakeHost(
  overrides: Record<string, Record<string, unknown> | (() => unknown)> = {},
): {
  host: HostShape;
  calls: Array<{ method: string; params: Record<string, unknown> }>;
  emit: (event: { s: number; k: string; d: Record<string, unknown> }) => void;
  emitVideo: (stream: MediaStream | null) => void;
  emitStatus: (status: string) => void;
} {
  const calls: Array<{ method: string; params: Record<string, unknown> }> = [];
  let eventHandler: EventHandler | undefined;
  let statusHandler: ((status: string) => void) | undefined;
  const videoHandlers: Array<(stream: MediaStream | null) => void> = [];
  const replies: Record<string, unknown> = {
    "screen.sources": SOURCES,
    "screen.snapshot": {
      mime: "image/jpeg",
      data: "/9j/4AAQSkZJRg==",
      width: 64,
      height: 36,
    },
    "screen.open": {
      session_id: "scr_1",
      signal: {
        kind: "screen",
        session_id: "scr_1",
        source: "host",
        mode: "view",
      },
    },
    "screen.control": { ok: true, control: true, paused: true },
    "screen.input": { ok: true },
    "screen.close": { closed: true },
    "screen.stop_bot": {
      cancelled: true,
      status: "cancelled",
      turn_id: "turn_1",
    },
    ...overrides,
  };
  const host: HostShape = {
    call: vi.fn(async (method: string, params: Record<string, unknown>) => {
      calls.push({ method, params });
      const reply = replies[method];
      return typeof reply === "function"
        ? await (reply as () => unknown)()
        : (reply ?? {});
    }),
    onEvent: vi.fn((handler: EventHandler) => {
      eventHandler = handler;
      return () => undefined;
    }),
    onScreencast: vi.fn(() => () => undefined),
    onScreenVideo: vi.fn((handler: (stream: MediaStream | null) => void) => {
      videoHandlers.push(handler);
      return () => {
        const index = videoHandlers.indexOf(handler);
        if (index >= 0) videoHandlers.splice(index, 1);
      };
    }),
    enableScreenVideo: vi.fn(async () => undefined),
    onStatus: vi.fn((handler: (status: string) => void) => {
      statusHandler = handler;
      handler("connected");
      return () => {
        statusHandler = undefined;
      };
    }),
    onTick: vi.fn(() => () => undefined),
    transcribe: vi.fn(async () => ({})),
    speak: vi.fn(async () => ({})),
  };
  return {
    host,
    calls,
    emit: (event) => {
      eventHandler?.(event);
    },
    emitVideo: (stream: MediaStream | null) => {
      for (const handler of [...videoHandlers]) handler(stream);
    },
    emitStatus: (status: string) => {
      statusHandler?.(status);
    },
  };
}

async function mountPanel(
  host: HostShape,
  props: Record<string, unknown> = {},
): Promise<{ unmount: () => void }> {
  const componentPath = "../../src/app/computer/ComputerPanel.tsx";
  const { ComputerPanel } = await import(componentPath);
  const { HostClientContext } = await import("../../src/client/hooks.ts");
  const view = render(
    <HostClientContext.Provider value={host as never}>
      <ComputerPanel botId="bot_a" pollMs={40} {...props} />
    </HostClientContext.Provider>,
  );
  await vi.waitFor(() =>
    expect(screen.getByRole("button", { name: "Host" })).toBeTruthy(),
  );
  return { unmount: () => view.unmount() };
}

async function takeControl(fake: ReturnType<typeof fakeHost>): Promise<void> {
  await mountPanel(fake.host);
  fireEvent.click(screen.getByRole("button", { name: "Expand" }));
  fireEvent.click(await screen.findByRole("button", { name: "Take control" }));
  await screen.findByRole("button", { name: "Release control" });
}

test("panel tabs Details Library Computer", async () => {
  const { startHarness } = await import("../chat/host.ts");
  const { RightPanel } = await import("../../src/app/shell/RightPanel.tsx");
  const { Shell } = await import("../../src/app/shell/Shell.tsx");
  const harness = await startHarness({
    "history.read": { actions: [] },
    "system.info": { caps: { panel_methods: PANEL_METHODS } },
    "bots.get": {
      id: "bot_a",
      name: "Alpha",
      browser_enabled: true,
      computer_use: true,
    },
    "screen.sources": SOURCES,
  });
  try {
    render(
      <Shell
        path="/bots/bot_a"
        sidebar={<nav aria-label="Fleet">Navigation</nav>}
        panel={<RightPanel botId="bot_a" agentId={null} />}
      >
        <p>Conversation</p>
      </Shell>,
    );
    for (const name of ["Details", "Library", "Computer"]) {
      await vi.waitFor(() =>
        expect(screen.getByRole("tab", { name })).toBeTruthy(),
      );
    }
  } finally {
    harness.stop();
  }
});

test("thumbnail polls snapshot when collapsed", async () => {
  const fake = fakeHost();
  await mountPanel(fake.host);
  await vi.waitFor(() =>
    expect(
      fake.calls.filter((call) => call.method === "screen.snapshot").length,
    ).toBeGreaterThan(0),
  );
  expect(
    fake.calls.filter((call) => call.method === "screen.open"),
  ).toHaveLength(0);
  expect(screen.getByAltText("Screen thumbnail")).toBeTruthy();
});

test("thumbnail snapshot error shows the reason without a placeholder", async () => {
  let fail = true;
  const fake = fakeHost({
    "screen.snapshot": () => {
      if (fail) {
        throw new Error("screen capture is turned off");
      }
      return {
        mime: "image/jpeg",
        data: "/9j/4AAQSkZJRg==",
        width: 64,
        height: 36,
      };
    },
  });
  await mountPanel(fake.host, { pollMs: 20 });
  await vi.waitFor(() =>
    expect(screen.getByRole("alert").textContent).toContain(
      "screen capture is turned off",
    ),
  );
  expect(screen.queryByAltText("Screen thumbnail")).toBeNull();
  expect(screen.queryByText(/Loading thumbnail/)).toBeNull();
  fail = false;
  await vi.waitFor(() =>
    expect(screen.getByAltText("Screen thumbnail")).toBeTruthy(),
  );
  expect(screen.queryByRole("alert")).toBeNull();
});

test("expand starts video", async () => {
  const fake = fakeHost();
  await mountPanel(fake.host);
  fireEvent.click(screen.getByRole("button", { name: "Expand" }));
  await vi.waitFor(() =>
    expect(
      fake.calls.some(
        (call) =>
          call.method === "screen.open" &&
          call.params.bot_id === "bot_a" &&
          call.params.source === "host" &&
          call.params.mode === "view",
      ),
    ).toBe(true),
  );
  await vi.waitFor(() =>
    expect(screen.getByLabelText("Live screen")).toBeTruthy(),
  );
});

test("take control sends normalized input", async () => {
  const fake = fakeHost();
  await mountPanel(fake.host);
  fireEvent.click(screen.getByRole("button", { name: "Expand" }));
  await vi.waitFor(() =>
    expect(fake.calls.some((call) => call.method === "screen.open")).toBe(true),
  );
  const take = await screen.findByRole("button", { name: "Take control" });
  fireEvent.click(take);
  await vi.waitFor(() =>
    expect(
      fake.calls.some(
        (call) =>
          call.method === "screen.control" &&
          call.params.session_id === "scr_1" &&
          call.params.on === true,
      ),
    ).toBe(true),
  );
  await screen.findByRole("button", { name: "Release control" });
  const layer = screen.getByLabelText("Screen control");
  fireEvent.mouseMove(layer, { clientX: 320, clientY: 100 });
  fireEvent.mouseDown(layer, { clientX: 320, clientY: 100, button: 0 });
  fireEvent.mouseUp(layer, { clientX: 320, clientY: 100, button: 0 });
  await vi.waitFor(() => {
    const inputs = fake.calls.filter((call) => call.method === "screen.input");
    expect(inputs.length).toBeGreaterThanOrEqual(2);
    const event = inputs[0]?.params.event as Record<string, unknown>;
    expect(event.x).toBeCloseTo(0.5, 2);
    expect(event.y).toBeCloseTo(0.25, 2);
    expect(["move", "down", "up"]).toContain(event.t);
  });
});

test("control sends drags, right and middle buttons, and forward delete", async () => {
  const fake = fakeHost();
  await mountPanel(fake.host);
  fireEvent.click(screen.getByRole("button", { name: "Expand" }));
  await vi.waitFor(() =>
    expect(fake.calls.some((call) => call.method === "screen.open")).toBe(true),
  );
  const take = await screen.findByRole("button", { name: "Take control" });
  fireEvent.click(take);
  await screen.findByRole("button", { name: "Release control" });
  const layer = screen.getByLabelText("Screen control");
  fireEvent.mouseDown(layer, { clientX: 100, clientY: 100, button: 2 });
  fireEvent.mouseMove(layer, { clientX: 150, clientY: 120, button: 2 });
  fireEvent.mouseUp(layer, { clientX: 150, clientY: 120, button: 2 });
  fireEvent.mouseDown(layer, { clientX: 100, clientY: 100, button: 1 });
  fireEvent.mouseUp(layer, { clientX: 100, clientY: 100, button: 1 });
  fireEvent.keyDown(layer, { key: "Delete" });
  await vi.waitFor(() => {
    const inputs = fake.calls
      .filter((call) => call.method === "screen.input")
      .map((call) => call.params.event as Record<string, unknown>);
    expect(inputs).toEqual(
      expect.arrayContaining([
        expect.objectContaining({ t: "down", button: 2 }),
        expect.objectContaining({ t: "move", button: 2 }),
        expect.objectContaining({ t: "up", button: 2 }),
        expect.objectContaining({ t: "down", button: 1 }),
        expect.objectContaining({ t: "up", button: 1 }),
        expect.objectContaining({ t: "key", key: "Delete" }),
      ]),
    );
  });
});

test("control tracks multiple held buttons independently", async () => {
  const fake = fakeHost();
  await mountPanel(fake.host);
  fireEvent.click(screen.getByRole("button", { name: "Expand" }));
  await vi.waitFor(() =>
    expect(fake.calls.some((call) => call.method === "screen.open")).toBe(true),
  );
  const take = await screen.findByRole("button", { name: "Take control" });
  fireEvent.click(take);
  await screen.findByRole("button", { name: "Release control" });
  const layer = screen.getByLabelText("Screen control");
  fireEvent.mouseDown(layer, { clientX: 100, clientY: 100, button: 0 });
  fireEvent.mouseDown(layer, { clientX: 100, clientY: 100, button: 2 });
  fireEvent.mouseUp(window, { clientX: 120, clientY: 110, button: 2 });
  fireEvent.mouseUp(window, { clientX: 130, clientY: 120, button: 0 });
  await vi.waitFor(() => {
    const ups = fake.calls
      .filter(
        (call) =>
          call.method === "screen.input" &&
          (call.params.event as Record<string, unknown>).t === "up",
      )
      .map((call) => call.params.event as Record<string, unknown>);
    expect(ups.map((event) => event.button)).toEqual([2, 0]);
  });
});

test("control sends wheel deltas in pixels", async () => {
  const fake = fakeHost();
  await mountPanel(fake.host);
  fireEvent.click(screen.getByRole("button", { name: "Expand" }));
  await vi.waitFor(() =>
    expect(fake.calls.some((call) => call.method === "screen.open")).toBe(true),
  );
  const take = await screen.findByRole("button", { name: "Take control" });
  fireEvent.click(take);
  await screen.findByRole("button", { name: "Release control" });
  const layer = screen.getByLabelText("Screen control");
  fireEvent.wheel(layer, {
    clientX: 320,
    clientY: 100,
    deltaX: 120,
    deltaY: -240,
  });
  await vi.waitFor(() => {
    const wheel = fake.calls.find(
      (call) =>
        call.method === "screen.input" &&
        (call.params.event as Record<string, unknown>).t === "wheel",
    );
    expect(wheel).toBeTruthy();
    const event = wheel?.params.event as Record<string, unknown>;
    expect(event.dx).toBe(120);
    expect(event.dy).toBe(-240);
  });
});

test.each([
  { mode: "line", deltaMode: 1, delta: 3, pixels: 120 },
  { mode: "page", deltaMode: 2, delta: 1, pixels: 600 },
])(
  "control turns $mode wheel deltas into pixels",
  async ({ deltaMode, delta, pixels }) => {
    const fake = fakeHost();
    await takeControl(fake);
    const layer = screen.getByLabelText("Screen control");
    Object.defineProperty(layer, "clientHeight", { value: 600 });
    fireEvent.wheel(layer, { deltaMode, deltaY: delta });
    await vi.waitFor(() => {
      const wheel = fake.calls.find((call) => call.method === "screen.input");
      expect(wheel?.params.event).toMatchObject({
        t: "wheel",
        dx: 0,
        dy: pixels,
      });
    });
  },
);

test("paired host client video subscription reaches the panel", async () => {
  const fake = fakeHost();
  await mountPanel(fake.host);
  fireEvent.click(screen.getByRole("button", { name: "Expand" }));
  await vi.waitFor(() =>
    expect(fake.calls.some((call) => call.method === "screen.open")).toBe(true),
  );
  await vi.waitFor(() =>
    expect(screen.getByLabelText("Live screen")).toBeTruthy(),
  );
  expect(fake.host.onScreenVideo).toBeDefined();
  expect(fake.host.enableScreenVideo).toBeDefined();
  const stream = { id: "paired-video" } as unknown as MediaStream;
  await act(async () => {
    fake.emitVideo(stream);
  });
  expect(
    (screen.getByLabelText("Live screen") as HTMLVideoElement).srcObject,
  ).toBe(stream);
});

test("mouse release outside the control surface still sends up", async () => {
  const fake = fakeHost();
  await mountPanel(fake.host);
  fireEvent.click(screen.getByRole("button", { name: "Expand" }));
  await vi.waitFor(() =>
    expect(fake.calls.some((call) => call.method === "screen.open")).toBe(true),
  );
  const take = await screen.findByRole("button", { name: "Take control" });
  fireEvent.click(take);
  await screen.findByRole("button", { name: "Release control" });
  const layer = screen.getByLabelText("Screen control");
  fireEvent.mouseDown(layer, { clientX: 320, clientY: 100, button: 0 });
  fireEvent.mouseUp(window, { clientX: 1280, clientY: -100, button: 0 });
  await vi.waitFor(() => {
    const ups = fake.calls.filter(
      (call) =>
        call.method === "screen.input" &&
        (call.params.event as Record<string, unknown>).t === "up",
    );
    expect(ups).toHaveLength(1);
    const event = ups[0]?.params.event as Record<string, unknown>;
    expect(event.x).toBe(1);
    expect(event.y).toBe(0);
    expect(event.button).toBe(0);
  });
});

test("bot activity overlay and Stop bot", async () => {
  const fake = fakeHost();
  await mountPanel(fake.host);
  fireEvent.click(screen.getByRole("button", { name: "Expand" }));
  await vi.waitFor(() =>
    expect(fake.calls.some((call) => call.method === "screen.open")).toBe(true),
  );
  await act(async () => {
    fake.emit({
      s: 1,
      k: "computer.action",
      d: {
        action_id: "act_1",
        bot_id: "bot_a",
        agent_id: "agent_1",
        tool: "click",
        target_app: "Finder",
        target_window: "Desktop",
        result_status: "ok",
      },
    });
  });
  await vi.waitFor(() => expect(screen.getByText("Bot activity")).toBeTruthy());
  expect(screen.getByText(/Finder/)).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Stop bot" }));
  await vi.waitFor(() =>
    expect(
      fake.calls.some(
        (call) =>
          call.method === "screen.stop_bot" && call.params.bot_id === "bot_a",
      ),
    ).toBe(true),
  );
});

test("stop bot failure shows the typed reason and keeps the activity", async () => {
  const message = "could not stop the bot; its turn may still be running";
  const fake = fakeHost({
    "screen.stop_bot": () => {
      throw new Error(message);
    },
  });
  await mountPanel(fake.host);
  fireEvent.click(screen.getByRole("button", { name: "Expand" }));
  await vi.waitFor(() =>
    expect(fake.calls.some((call) => call.method === "screen.open")).toBe(true),
  );
  await act(async () => {
    fake.emit({
      s: 1,
      k: "computer.action",
      d: {
        action_id: "act_1",
        bot_id: "bot_a",
        agent_id: "agent_1",
        tool: "click",
        target_app: "Finder",
        target_window: "Desktop",
        result_status: "ok",
      },
    });
  });
  await vi.waitFor(() => expect(screen.getByText("Bot activity")).toBeTruthy());
  fireEvent.click(screen.getByRole("button", { name: "Stop bot" }));
  await vi.waitFor(() =>
    expect(screen.getByRole("alert").textContent).toContain(message),
  );
  expect(screen.getByText("Bot activity")).toBeTruthy();
  expect(screen.queryByLabelText("Live screen")).toBeNull();
});

test("assist card opens panel on browser source", async () => {
  const { startHarness, requestParams } = await import("../chat/host.ts");
  const { A2UISurface } = await import("../../src/app/genui/A2UISurface.tsx");
  const { RightPanel } = await import("../../src/app/shell/RightPanel.tsx");
  const { Shell } = await import("../../src/app/shell/Shell.tsx");
  const harness = await startHarness({
    "history.read": { actions: [] },
    "system.info": { caps: { panel_methods: PANEL_METHODS } },
    "bots.get": { id: "bot_a", name: "Alpha", browser_enabled: true },
    "screen.sources": SOURCES,
    "browser.view.open": { view_id: null, assist: null },
    "ui.action": { status: "accepted" },
  });
  try {
    const messages = [
      {
        version: "v0.9",
        createSurface: {
          surfaceId: "browser-assist-asst_1",
          catalogId: "https://sevn.bot/a2ui/catalog.json",
        },
      },
      {
        version: "v0.9",
        updateComponents: {
          surfaceId: "browser-assist-asst_1",
          components: [
            {
              id: "root",
              component: "sevn.AssistCard",
              prompt: "Log in to the fixture",
            },
          ],
        },
      },
    ];
    render(
      <Shell
        path="/bots/bot_a"
        sidebar={<nav aria-label="Fleet">Navigation</nav>}
        panel={<RightPanel botId="bot_a" agentId={null} />}
      >
        <A2UISurface surfaceId="browser-assist-asst_1" messages={messages} />
      </Shell>,
    );
    const button = await screen.findByRole("button", {
      name: "Open browser view",
    });
    fireEvent.click(button);
    await vi.waitFor(() =>
      expect(
        screen
          .getByRole("tab", { name: "Computer" })
          .getAttribute("aria-selected"),
      ).toBe("true"),
    );
    await vi.waitFor(() =>
      expect(
        screen
          .getByRole("button", { name: "Browser" })
          .getAttribute("aria-pressed"),
      ).toBe("true"),
    );
    expect(requestParams(harness.requests, "ui.action")).toEqual([]);
  } finally {
    harness.stop();
  }
});

test("permissions fallback shown", async () => {
  const fake = fakeHost({
    "screen.sources": {
      sources: [
        {
          source: "host",
          available: false,
          status: "needs_permission",
          control: false,
          reason: "Screen Recording permission is needed",
        },
        {
          source: "browser",
          available: true,
          status: "available",
          control: true,
        },
      ],
    },
  });
  await mountPanel(fake.host);
  await vi.waitFor(() =>
    expect(screen.getByText(/Screen Recording permission/i)).toBeTruthy(),
  );
  expect(screen.queryByLabelText("Live screen")).toBeNull();
});

test("changing initial source while expanded and controlling closes the host session", async () => {
  const fake = fakeHost({
    "browser.view.open": { view_id: "bv_1", assist: null },
  });
  const { HostClientContext } = await import("../../src/client/hooks.ts");
  const { ComputerPanel } = await import(
    "../../src/app/computer/ComputerPanel.tsx"
  );
  const view = render(
    <HostClientContext.Provider value={fake.host as never}>
      <ComputerPanel botId="bot_a" pollMs={40} initialSource="host" />
    </HostClientContext.Provider>,
  );
  await vi.waitFor(() =>
    expect(screen.getByRole("button", { name: "Host" })).toBeTruthy(),
  );
  fireEvent.click(screen.getByRole("button", { name: "Expand" }));
  await vi.waitFor(() =>
    expect(fake.calls.some((call) => call.method === "screen.open")).toBe(true),
  );
  fireEvent.click(await screen.findByRole("button", { name: "Take control" }));
  await screen.findByRole("button", { name: "Release control" });
  expect(screen.getByLabelText("Live screen")).toBeTruthy();

  view.rerender(
    <HostClientContext.Provider value={fake.host as never}>
      <ComputerPanel botId="bot_a" pollMs={40} initialSource="browser" />
    </HostClientContext.Provider>,
  );
  await vi.waitFor(() =>
    expect(
      fake.calls.some(
        (call) =>
          call.method === "screen.close" && call.params.session_id === "scr_1",
      ),
    ).toBe(true),
  );
  await vi.waitFor(() =>
    expect(screen.getByRole("region", { name: "Browser view" })).toBeTruthy(),
  );
  expect(screen.queryByLabelText("Live screen")).toBeNull();
  expect(screen.queryByRole("button", { name: "Release control" })).toBeNull();
});

test("unavailable non-permission source shows plain reason without macOS guide", async () => {
  const fake = fakeHost({
    "screen.sources": {
      sources: [
        {
          source: "host",
          available: false,
          status: "unavailable",
          control: false,
          reason: "screen capture is turned off",
        },
        {
          source: "browser",
          available: true,
          status: "available",
          control: true,
        },
      ],
    },
  });
  await mountPanel(fake.host);
  await vi.waitFor(() =>
    expect(screen.getByText("screen capture is turned off")).toBeTruthy(),
  );
  expect(screen.queryByText(/System Settings/)).toBeNull();
});

test("window blur releases held buttons at the last pointer position", async () => {
  const fake = fakeHost();
  await mountPanel(fake.host);
  fireEvent.click(screen.getByRole("button", { name: "Expand" }));
  await vi.waitFor(() =>
    expect(fake.calls.some((call) => call.method === "screen.open")).toBe(true),
  );
  fireEvent.click(await screen.findByRole("button", { name: "Take control" }));
  await screen.findByRole("button", { name: "Release control" });
  const layer = screen.getByLabelText("Screen control");
  fireEvent.mouseDown(layer, { clientX: 100, clientY: 100, button: 2 });
  fireEvent.mouseMove(layer, { clientX: 320, clientY: 200, button: 2 });
  await act(async () => {
    window.dispatchEvent(new Event("blur"));
  });
  await vi.waitFor(() => {
    const ups = fake.calls.filter(
      (call) =>
        call.method === "screen.input" &&
        (call.params.event as Record<string, unknown>).t === "up",
    );
    expect(ups).toHaveLength(1);
    const event = ups[0]?.params.event as Record<string, unknown>;
    expect(event.button).toBe(2);
    expect(event.x).toBeCloseTo(0.5, 2);
    expect(event.y).toBeCloseTo(0.5, 2);
  });
});

test("panel tabs hide Library and Computer when the host lacks those capabilities", async () => {
  const { startHarness } = await import("../chat/host.ts");
  const { RightPanel } = await import("../../src/app/shell/RightPanel.tsx");
  const { Shell } = await import("../../src/app/shell/Shell.tsx");
  const harness = await startHarness({
    "history.read": { actions: [] },
    "system.info": { caps: { panel_methods: [] } },
    "bots.get": {
      id: "bot_a",
      name: "Alpha",
      browser_enabled: true,
      computer_use: true,
    },
  });
  try {
    render(
      <Shell
        path="/bots/bot_a"
        sidebar={<nav aria-label="Fleet">Navigation</nav>}
        panel={<RightPanel botId="bot_a" agentId={null} />}
      >
        <p>Conversation</p>
      </Shell>,
    );
    await vi.waitFor(() =>
      expect(screen.getByRole("tab", { name: "Details" })).toBeTruthy(),
    );
    expect(screen.queryByRole("tab", { name: "Library" })).toBeNull();
    expect(screen.queryByRole("tab", { name: "Computer" })).toBeNull();
  } finally {
    harness.stop();
  }
});

test("a hidden right panel closes the screen view and stops polling", async () => {
  const { RightPanel } = await import("../../src/app/shell/RightPanel.tsx");
  const { PanelOpenContext } = await import("../../src/app/shell/panelOpen.ts");
  const { HostClientContext } = await import("../../src/client/hooks.ts");
  const fake = fakeHost({
    "history.read": { actions: [] },
    "system.info": { caps: { panel_methods: PANEL_METHODS } },
  });
  const panel = (open: boolean) => (
    <HostClientContext.Provider value={fake.host as never}>
      <PanelOpenContext.Provider value={open}>
        <RightPanel botId="bot_a" agentId={null} />
      </PanelOpenContext.Provider>
    </HostClientContext.Provider>
  );
  const view = render(panel(true));
  fireEvent.click(await screen.findByRole("tab", { name: "Computer" }));
  fireEvent.click(await screen.findByRole("button", { name: "Expand" }));
  fireEvent.click(await screen.findByRole("button", { name: "Take control" }));
  await screen.findByRole("button", { name: "Release control" });
  view.rerender(panel(false));
  await vi.waitFor(() =>
    expect(fake.calls.some((call) => call.method === "screen.close")).toBe(
      true,
    ),
  );
  expect(screen.queryByLabelText("Computer panel")).toBeNull();
  view.rerender(panel(true));
  expect(await screen.findByRole("button", { name: "Expand" })).toBeTruthy();
});

test("take control focuses the surface and captures typed keys and paste", async () => {
  const fake = fakeHost();
  await mountPanel(fake.host);
  fireEvent.click(screen.getByRole("button", { name: "Expand" }));
  await vi.waitFor(() =>
    expect(fake.calls.some((call) => call.method === "screen.open")).toBe(true),
  );
  fireEvent.click(await screen.findByRole("button", { name: "Take control" }));
  await screen.findByRole("button", { name: "Release control" });
  const layer = screen.getByLabelText("Screen control");
  expect(document.activeElement).toBe(layer);
  const video = screen.getByLabelText("Live screen");
  fireEvent.mouseDown(video, { clientX: 100, clientY: 100, button: 0 });
  fireEvent.mouseUp(video, { clientX: 100, clientY: 100, button: 0 });
  expect(document.activeElement).toBe(layer);
  fireEvent.keyDown(layer, { key: "a" });
  fireEvent.paste(layer, {
    clipboardData: { getData: () => "pasted text" },
  });
  await vi.waitFor(() => {
    const inputs = fake.calls
      .filter((call) => call.method === "screen.input")
      .map((call) => call.params.event as Record<string, unknown>);
    expect(inputs).toEqual(
      expect.arrayContaining([
        expect.objectContaining({ t: "key", key: "a" }),
        expect.objectContaining({ t: "paste", text: "pasted text" }),
      ]),
    );
  });
});

test("paste shortcut lets the native paste event carry the clipboard text", async () => {
  const fake = fakeHost();
  await mountPanel(fake.host);
  fireEvent.click(screen.getByRole("button", { name: "Expand" }));
  await vi.waitFor(() =>
    expect(fake.calls.some((call) => call.method === "screen.open")).toBe(true),
  );
  fireEvent.click(await screen.findByRole("button", { name: "Take control" }));
  await screen.findByRole("button", { name: "Release control" });
  const layer = screen.getByLabelText("Screen control");
  const paste = { clipboardData: { getData: () => "clip" } };
  fireEvent.keyDown(layer, { key: "v", metaKey: true });
  fireEvent.paste(layer, paste);
  fireEvent.keyDown(layer, { key: "v", ctrlKey: true });
  fireEvent.paste(layer, paste);
  await vi.waitFor(() => {
    const inputs = fake.calls
      .filter((call) => call.method === "screen.input")
      .map((call) => call.params.event as Record<string, unknown>);
    expect(
      inputs.filter((event) => event.t === "paste" && event.text === "clip"),
    ).toHaveLength(2);
    expect(inputs.filter((event) => event.t === "key")).toHaveLength(0);
  });
});

test("Collapse retries a failed close, reports a second failure and never stops the bot", async () => {
  let failures = 2;
  const fake = fakeHost({
    "screen.close": () => {
      if (failures > 0) {
        failures -= 1;
        throw new Error("close failed");
      }
      return { closed: true };
    },
  });
  await takeControl(fake);
  fireEvent.click(screen.getByRole("button", { name: "Collapse" }));
  await vi.waitFor(() =>
    expect(screen.getByRole("alert").textContent).toContain("close failed"),
  );
  expect(screen.getByRole("button", { name: "Release control" })).toBeTruthy();
  failures = 1;
  fireEvent.click(screen.getByRole("button", { name: "Collapse" }));
  await vi.waitFor(() =>
    expect(screen.queryByLabelText("Live screen")).toBeNull(),
  );
  expect(screen.queryByRole("alert")).toBeNull();
  expect(
    fake.calls.filter((call) => call.method === "screen.close"),
  ).toHaveLength(4);
  expect(fake.calls.some((call) => call.method === "screen.stop_bot")).toBe(
    false,
  );
});

test("losing the video link ends control and says so", async () => {
  const fake = fakeHost();
  await takeControl(fake);
  act(() => fake.emitVideo(null));
  expect(screen.queryByRole("button", { name: "Release control" })).toBeNull();
  expect(screen.queryByLabelText("Live screen")).toBeNull();
  expect(screen.getByRole("alert").textContent).toContain("disconnected");
  fireEvent.click(screen.getByRole("button", { name: "Expand" }));
  await screen.findByRole("button", { name: "Take control" });
  expect(screen.queryByRole("alert")).toBeNull();
});

test("bot activity does not take focus from another field while in control", async () => {
  const fake = fakeHost();
  await takeControl(fake);
  const composer = document.createElement("textarea");
  document.body.append(composer);
  try {
    composer.focus();
    act(() =>
      fake.emit({
        s: 1,
        k: "computer.action",
        d: { action_id: "act_1", bot_id: "bot_a", tool: "click" },
      }),
    );
    expect(screen.getByText("Bot activity")).toBeTruthy();
    expect(document.activeElement).toBe(composer);
  } finally {
    composer.remove();
  }
});

test("AltGr and Mac Option characters are sent as text, shortcuts as keys", async () => {
  const fake = fakeHost();
  await takeControl(fake);
  const surface = screen.getByLabelText("Screen control");
  const platform = vi.spyOn(navigator, "platform", "get");
  platform.mockReturnValue("Win32");
  fireEvent.keyDown(surface, {
    key: "@",
    ctrlKey: true,
    altKey: true,
    modifierAltGraph: true,
  });
  fireEvent.keyDown(surface, { key: "f", altKey: true });
  platform.mockReturnValue("MacIntel");
  fireEvent.keyDown(surface, { key: "{", altKey: true, shiftKey: true });
  fireEvent.keyDown(surface, { key: "ArrowLeft", altKey: true });
  await vi.waitFor(() =>
    expect(
      fake.calls
        .filter((call) => call.method === "screen.input")
        .map((call) => call.params.event),
    ).toEqual([
      { t: "text", text: "@" },
      { t: "key", key: "f", mods: ["alt"] },
      { t: "text", text: "{" },
      { t: "key", key: "ArrowLeft", mods: ["alt"] },
    ]),
  );
});

test("the wheel scrolls the page unless the user has control", async () => {
  const fake = fakeHost();
  await mountPanel(fake.host);
  fireEvent.click(screen.getByRole("button", { name: "Expand" }));
  const surface = await screen.findByLabelText("Screen control");
  // fireEvent returns false when the default action was prevented.
  expect(fireEvent.wheel(surface, { deltaY: 100 })).toBe(true);
  fireEvent.click(await screen.findByRole("button", { name: "Take control" }));
  await screen.findByRole("button", { name: "Release control" });
  expect(fireEvent.wheel(surface, { deltaY: 100 })).toBe(false);
});

test("collapsed snapshot polling does not overlap a slow host request", async () => {
  let active = 0;
  let maxActive = 0;
  const fake = fakeHost({
    "screen.snapshot": () => {
      active += 1;
      maxActive = Math.max(maxActive, active);
      return new Promise((resolve) => {
        setTimeout(() => {
          active -= 1;
          resolve({
            mime: "image/jpeg",
            data: "/9j/4AAQSkZJRg==",
            width: 64,
            height: 36,
          });
        }, 30);
      });
    },
  });
  await mountPanel(fake.host, { pollMs: 10 });
  await vi.waitFor(
    () =>
      expect(
        fake.calls.filter((call) => call.method === "screen.snapshot").length,
      ).toBeGreaterThanOrEqual(2),
    { timeout: 2000 },
  );
  expect(maxActive).toBe(1);
});

test("unmount while screen.open is in flight closes the late session", async () => {
  let resolveOpen: ((value: unknown) => void) | undefined;
  const fake = fakeHost({
    "screen.open": () =>
      new Promise((resolve) => {
        resolveOpen = resolve;
      }),
  });
  const mounted = await mountPanel(fake.host);
  fireEvent.click(screen.getByRole("button", { name: "Expand" }));
  await vi.waitFor(() => expect(resolveOpen).toBeDefined());
  mounted.unmount();
  resolveOpen?.({
    session_id: "scr_late",
    signal: {
      kind: "screen",
      session_id: "scr_late",
      source: "host",
      mode: "view",
    },
  });
  await vi.waitFor(() =>
    expect(
      fake.calls.some(
        (call) =>
          call.method === "screen.close" &&
          call.params.session_id === "scr_late",
      ),
    ).toBe(true),
  );
});

test("source change while screen.open is in flight closes the late session", async () => {
  let resolveOpen: ((value: unknown) => void) | undefined;
  const fake = fakeHost({
    "screen.open": () =>
      new Promise((resolve) => {
        resolveOpen = resolve;
      }),
    "browser.view.open": { view_id: "bv_1", assist: null },
  });
  await mountPanel(fake.host, { initialSource: "host" });
  fireEvent.click(screen.getByRole("button", { name: "Expand" }));
  await vi.waitFor(() => expect(resolveOpen).toBeDefined());
  fireEvent.click(screen.getByRole("button", { name: "Browser" }));
  resolveOpen?.({
    session_id: "scr_late",
    signal: {
      kind: "screen",
      session_id: "scr_late",
      source: "host",
      mode: "view",
    },
  });
  await vi.waitFor(() =>
    expect(
      fake.calls.some(
        (call) =>
          call.method === "screen.close" &&
          call.params.session_id === "scr_late",
      ),
    ).toBe(true),
  );
  expect(screen.queryByLabelText("Live screen")).toBeNull();
});

test("initial source change retries a failed close and never stops the bot", async () => {
  let closes = 0;
  const fake = fakeHost({
    "screen.close": () => {
      closes += 1;
      if (closes === 1) throw new Error("close failed");
      return { closed: true };
    },
    "browser.view.open": { view_id: "bv_1", assist: null },
  });
  const { HostClientContext } = await import("../../src/client/hooks.ts");
  const { ComputerPanel } = await import(
    "../../src/app/computer/ComputerPanel.tsx"
  );
  const view = render(
    <HostClientContext.Provider value={fake.host as never}>
      <ComputerPanel botId="bot_a" pollMs={40} initialSource="host" />
    </HostClientContext.Provider>,
  );
  await vi.waitFor(() =>
    expect(screen.getByRole("button", { name: "Host" })).toBeTruthy(),
  );
  fireEvent.click(screen.getByRole("button", { name: "Expand" }));
  await vi.waitFor(() =>
    expect(fake.calls.some((call) => call.method === "screen.open")).toBe(true),
  );
  view.rerender(
    <HostClientContext.Provider value={fake.host as never}>
      <ComputerPanel botId="bot_a" pollMs={40} initialSource="browser" />
    </HostClientContext.Provider>,
  );
  await vi.waitFor(() =>
    expect(screen.getByRole("region", { name: "Browser view" })).toBeTruthy(),
  );
  expect(closes).toBe(2);
  expect(fake.calls.some((call) => call.method === "screen.stop_bot")).toBe(
    false,
  );
});

test("expand shows a live-video error and stays collapsed when link negotiation fails", async () => {
  const fake = fakeHost();
  fake.host.enableScreenVideo = vi.fn(async () => {
    throw new Error(
      "Screen video requires the sevn-link transport on the host",
    );
  });
  await mountPanel(fake.host);
  await vi.waitFor(() =>
    expect(
      fake.calls.filter((call) => call.method === "screen.snapshot").length,
    ).toBeGreaterThan(0),
  );
  fireEvent.click(screen.getByRole("button", { name: "Expand" }));
  await vi.waitFor(() =>
    expect(screen.getByRole("alert").textContent).toContain(
      "requires the sevn-link transport",
    ),
  );
  expect(fake.calls.some((call) => call.method === "screen.open")).toBe(false);
  expect(screen.getByRole("button", { name: "Expand" })).toBeTruthy();
  expect(screen.queryByLabelText("Live screen")).toBeNull();
  expect(screen.getByAltText("Screen thumbnail")).toBeTruthy();
});

test.each([
  "Screen Recording permission is needed to view this Mac",
  "the display is asleep",
])(
  "expand shows a capture-start error and stays collapsed: %s",
  async (message) => {
    const fake = fakeHost({
      "screen.open": () => {
        throw new Error(message);
      },
    });
    await mountPanel(fake.host);
    await vi.waitFor(() =>
      expect(
        fake.calls.filter((call) => call.method === "screen.snapshot").length,
      ).toBeGreaterThan(0),
    );
    fireEvent.click(screen.getByRole("button", { name: "Expand" }));
    await vi.waitFor(() =>
      expect(screen.getByRole("alert").textContent).toContain(message),
    );
    expect(fake.host.enableScreenVideo).toHaveBeenCalledTimes(1);
    expect(fake.calls.some((call) => call.method === "screen.open")).toBe(true);
    expect(screen.getByRole("button", { name: "Expand" })).toBeTruthy();
    expect(screen.queryByLabelText("Live screen")).toBeNull();
    expect(screen.getByAltText("Screen thumbnail")).toBeTruthy();
  },
);

test("a host disconnect while Expand is awaiting video clears busy", async () => {
  let resolveVideo: (() => void) | undefined;
  const fake = fakeHost();
  fake.host.enableScreenVideo = vi.fn(
    () =>
      new Promise<void>((resolve) => {
        resolveVideo = resolve;
      }),
  );
  await mountPanel(fake.host);
  await vi.waitFor(() =>
    expect(
      fake.calls.filter((call) => call.method === "screen.snapshot").length,
    ).toBeGreaterThan(0),
  );
  fireEvent.click(screen.getByRole("button", { name: "Expand" }));
  await vi.waitFor(() =>
    expect(fake.host.enableScreenVideo).toHaveBeenCalledTimes(1),
  );
  expect(
    (screen.getByRole("button", { name: "Expand" }) as HTMLButtonElement)
      .disabled,
  ).toBe(true);
  act(() => fake.emitStatus("idle"));
  await vi.waitFor(() =>
    expect(
      (screen.getByRole("button", { name: "Expand" }) as HTMLButtonElement)
        .disabled,
    ).toBe(false),
  );
  resolveVideo?.();
  await vi.waitFor(() =>
    expect(fake.calls.some((call) => call.method === "screen.open")).toBe(
      false,
    ),
  );
});

test("a host disconnect collapses an expanded screen view", async () => {
  const fake = fakeHost();
  await mountPanel(fake.host);
  await vi.waitFor(() =>
    expect(
      fake.calls.filter((call) => call.method === "screen.snapshot").length,
    ).toBeGreaterThan(0),
  );
  fireEvent.click(screen.getByRole("button", { name: "Expand" }));
  await vi.waitFor(() =>
    expect(screen.getByRole("button", { name: "Collapse" })).toBeTruthy(),
  );
  act(() => fake.emitStatus("idle"));
  await vi.waitFor(() =>
    expect(screen.getByRole("button", { name: "Expand" })).toBeTruthy(),
  );
  expect(screen.queryByRole("button", { name: "Collapse" })).toBeNull();
});

test("control forwards double-click count on down and up", async () => {
  const fake = fakeHost();
  await mountPanel(fake.host);
  fireEvent.click(screen.getByRole("button", { name: "Expand" }));
  await vi.waitFor(() =>
    expect(fake.calls.some((call) => call.method === "screen.open")).toBe(true),
  );
  const take = await screen.findByRole("button", { name: "Take control" });
  fireEvent.click(take);
  await screen.findByRole("button", { name: "Release control" });
  const layer = screen.getByLabelText("Screen control");
  fireEvent.mouseDown(layer, {
    clientX: 320,
    clientY: 100,
    button: 0,
    detail: 2,
  });
  fireEvent.mouseUp(layer, {
    clientX: 320,
    clientY: 100,
    button: 0,
    detail: 2,
  });
  await vi.waitFor(() => {
    const clicks = fake.calls
      .filter((call) => call.method === "screen.input")
      .map((call) => call.params.event as Record<string, unknown>)
      .filter((event) => event.t === "down" || event.t === "up");
    expect(clicks.map((event) => [event.t, event.click_count])).toEqual([
      ["down", 2],
      ["up", 2],
    ]);
  });
});

test("a view the host ended leaves control and says so", async () => {
  const fake = fakeHost();
  await takeControl(fake);
  const ended = (sessionId: string) =>
    act(() =>
      fake.emit({
        s: 1,
        k: "screen.session",
        d: { session_id: sessionId, bot_id: "bot_a", open: false },
      }),
    );
  ended("scr_of_another_client");
  expect(screen.getByRole("button", { name: "Release control" })).toBeTruthy();
  ended("scr_1");
  expect(screen.getByRole("button", { name: "Expand" })).toBeTruthy();
  expect(screen.queryByRole("button", { name: "Release control" })).toBeNull();
  expect(screen.getByRole("alert").textContent).toContain(
    "The screen view ended",
  );
});

test("stopping the bot here is not reported as a lost view", async () => {
  const ended = {
    s: 2,
    k: "screen.session",
    d: { session_id: "scr_1", bot_id: "bot_a", open: false },
  };
  const fake = fakeHost({
    "screen.stop_bot": () => {
      fake.emit(ended);
      return { cancelled: true, status: "cancelled", turn_id: "turn_1" };
    },
  });
  await takeControl(fake);
  act(() =>
    fake.emit({
      s: 1,
      k: "computer.action",
      d: { bot_id: "bot_a", tool: "click", result_status: "ok" },
    }),
  );
  fireEvent.click(screen.getByRole("button", { name: "Stop bot" }));
  await screen.findByRole("button", { name: "Expand" });
  expect(screen.queryByRole("alert")).toBeNull();
});
