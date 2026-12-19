import { afterEach, expect, test } from "vitest";
import { requestParams, rpcError, startHarness } from "../chat/host.ts";
import type { Component } from "../support/components.ts";

// Plan 0095 D8: web/src/app/bots/EvalsPanel.tsx exports `EvalsPanel({ botId })`.
// It calls `evals.runs` with `bot_id`, shows the latest score per suite in an element
// labelled "Latest score for <suite>", and a 30-day trend per suite in an element
// labelled "30-day trend for <suite>" with one `[data-run-id]` child per run.

const botId = "bot_nimbus";
const day = 24 * 60 * 60 * 1000;

function iso(daysAgo: number): string {
  return new Date(Date.now() - daysAgo * day).toISOString();
}

function run(
  id: string,
  suite: string,
  daysAgo: number,
  score: number | null,
  kind = "offline",
): Record<string, unknown> {
  return {
    id,
    kind,
    suite,
    bot_id: botId,
    runtime: "pydantic_ai",
    model: "anthropic:claude-haiku-4-5",
    started_at: iso(daysAgo),
    finished_at: iso(daysAgo),
    status: "done",
    summary: { cases: 4, passed: 3, failed: 1, score },
  };
}

const listed = {
  runs: [
    run("evr_core_new", "core", 1, 0.8),
    run("evr_online", "online", 2, 0.95, "online"),
    run("evr_core_mid", "core", 5, 0.5),
    run("evr_core_ten", "core", 10, 0.6),
    run("evr_core_old", "core", 35, 0.1),
  ],
};

async function loadEvalsPanel(): Promise<Component> {
  const modules = import.meta.glob("../../src/app/bots/EvalsPanel.tsx");
  const key = Object.keys(modules)[0];
  if (key === undefined) {
    throw new Error("EvalsPanel module is missing");
  }
  const loaded = (await modules[key]()) as Record<string, unknown>;
  const component = loaded.EvalsPanel;
  if (typeof component !== "function") {
    throw new Error("expected named export EvalsPanel");
  }
  return component as Component;
}

afterEach(async () => {
  const testing = await import("@testing-library/react");
  testing.cleanup();
});

test("asks for the bot's runs and shows the latest score per suite", async () => {
  const harness = await startHarness({ "evals.runs": listed });
  const testing = await import("@testing-library/react");
  try {
    const Panel = await loadEvalsPanel();
    testing.render(<Panel botId={botId} />);
    const core = await testing.screen.findByLabelText("Latest score for core");
    expect(core.textContent).toContain("80%");
    const online = testing.screen.getByLabelText("Latest score for online");
    expect(online.textContent).toContain("95%");
    const params = requestParams(harness.requests, "evals.runs").at(-1);
    expect(params?.bot_id).toBe(botId);
  } finally {
    harness.stop();
  }
});

test("the trend covers the last 30 days only", async () => {
  const harness = await startHarness({ "evals.runs": listed });
  const testing = await import("@testing-library/react");
  try {
    const Panel = await loadEvalsPanel();
    testing.render(<Panel botId={botId} />);
    const trend = await testing.screen.findByLabelText("30-day trend for core");
    const points = Array.from(trend.querySelectorAll("[data-run-id]")).map(
      (node) => node.getAttribute("data-run-id"),
    );
    expect(points.sort()).toEqual(
      ["evr_core_mid", "evr_core_new", "evr_core_ten"].sort(),
    );
    expect(points).not.toContain("evr_core_old");
  } finally {
    harness.stop();
  }
});

test("the trend covers 30 days when there are more runs than one page", async () => {
  // MC-2300cf: 20 online runs an hour fill a page of 500 in about a day.
  const total = 1200;
  const stored = Array.from({ length: total }, (_, index) =>
    run(`evr_${index}`, "online", (index * 40) / total, 0.9, "online"),
  );
  const harness = await startHarness({
    "evals.runs": (params: Record<string, unknown>) => {
      if (params.kind !== "online") {
        return { runs: [] };
      }
      const after = stored.findIndex((item) => item.id === params.before) + 1;
      return { runs: stored.slice(after, after + Number(params.limit)) };
    },
  });
  const testing = await import("@testing-library/react");
  try {
    const Panel = await loadEvalsPanel();
    testing.render(<Panel botId={botId} />);
    const trend = await testing.screen.findByLabelText(
      "30-day trend for online",
    );
    const points = trend.querySelectorAll("[data-run-id]").length;
    expect(points).toBeGreaterThanOrEqual(900);
    expect(points).toBeLessThanOrEqual(901);
    const pages = requestParams(harness.requests, "evals.runs").filter(
      (params) => params.kind === "online",
    );
    expect(pages.map((params) => params.before)).toEqual([
      undefined,
      "evr_499",
    ]);
  } finally {
    harness.stop();
  }
});

test("says so when the bot has no runs", async () => {
  const harness = await startHarness({ "evals.runs": { runs: [] } });
  const testing = await import("@testing-library/react");
  try {
    const Panel = await loadEvalsPanel();
    testing.render(<Panel botId={botId} />);
    await testing.screen.findByText("No eval runs yet");
    expect(testing.screen.queryByLabelText(/Latest score for/)).toBeNull();
  } finally {
    harness.stop();
  }
});

test("shows an alert when the runs cannot be loaded", async () => {
  const harness = await startHarness({
    "evals.runs": rpcError("internal", "boom"),
  });
  const testing = await import("@testing-library/react");
  try {
    const Panel = await loadEvalsPanel();
    testing.render(<Panel botId={botId} />);
    const alert = await testing.screen.findByRole("alert");
    expect(alert.textContent).toContain("Could not load evals");
  } finally {
    harness.stop();
  }
});

test("the Details tab mounts the panel only when the host offers evals.runs", async () => {
  const harness = await startHarness({ "evals.runs": listed });
  const testing = await import("@testing-library/react");
  const path = "../../src/app/shell/DetailsTab.tsx";
  const { DetailsTab } = (await import(path)) as { DetailsTab: Component };
  const bot = {
    id: botId,
    name: "Nimbus",
    runtime: "pydantic_ai",
    model: "local",
    instructions: "",
    avatar: "",
  };
  try {
    const first = testing.render(<DetailsTab bot={bot} available={[]} />);
    expect(testing.screen.queryByText("Evals")).toBeNull();
    first.unmount();
    testing.render(<DetailsTab bot={bot} available={["evals.runs"]} />);
    await testing.screen.findByText("Evals");
    await testing.screen.findByLabelText("Latest score for core");
  } finally {
    harness.stop();
  }
});
