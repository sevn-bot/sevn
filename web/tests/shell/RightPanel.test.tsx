import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect } from "vitest";
import { red } from "../support/red.ts";

afterEach(cleanup);

red("W3")(
  "reports measured usage, compactions, and unknown when a runtime omits its window",
  async () => {
    const path = "../../src/app/shell/ContextMeter.tsx";
    const { ContextMeter } = await import(path);
    const usage = {
      agent_id: "a",
      turn_id: "t",
      used_tokens: 400,
      window_tokens: 1000,
      compactions: ["previous"],
    };
    const page = render(<ContextMeter usage={usage} />);
    expect(screen.getByRole("meter").getAttribute("aria-valuenow")).toBe("40");
    expect(screen.getByLabelText(/compaction.*previous/i)).toBeTruthy();
    page.rerender(<ContextMeter usage={{ ...usage, window_tokens: null }} />);
    expect(screen.getByText(/unknown/i)).toBeTruthy();
    expect(screen.queryByRole("meter")).toBeNull();
  },
);

red("W3")(
  "combines history with new actions, newest first, and expands saved output with a turn link",
  async () => {
    const path = "../../src/app/shell/ActionsTab.tsx";
    const { ActionsTab } = await import(path);
    const first = {
      seq: 1,
      turn_id: "t1",
      agent_id: "a",
      kind: "file.read",
      name: "notes.md",
      output: "review",
    };
    const last = {
      seq: 2,
      turn_id: "t2",
      agent_id: "a",
      kind: "command",
      name: "pwd",
      exit_code: 0,
      output: "workspace",
    };
    render(<ActionsTab botId="b" actions={[first, last, last]} />);
    const buttons = screen.getAllByRole("button");
    expect(buttons).toHaveLength(2);
    expect(buttons[0]?.textContent).toContain("pwd");
    fireEvent.click(screen.getByRole("button", { name: /pwd/ }));
    expect(screen.getByText("workspace")).toBeTruthy();
    expect(
      screen.getByRole("link", { name: /turn/i }).getAttribute("href"),
    ).toContain("t2");
  },
);
