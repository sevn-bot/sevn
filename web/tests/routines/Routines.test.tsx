import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { afterEach, expect, vi } from "vitest";
import { red } from "../support/red.ts";

afterEach(cleanup);

const editorPath = "../../src/app/routines/Editor.tsx";
const listPath = "../../src/app/routines/List.tsx";
const run = red("W5");

run("routines editor presets and timezone", async () => {
  const { Editor } = await import(editorPath);
  const onSave = vi.fn().mockResolvedValue({});
  render(<Editor botId="bot_fixture" onSave={onSave} />);
  fireEvent.change(screen.getByLabelText(/name/i), {
    target: { value: "Daily review" },
  });
  fireEvent.change(screen.getByLabelText(/instruction/i), {
    target: { value: "Review." },
  });
  fireEvent.change(screen.getByLabelText(/preset/i), {
    target: { value: "daily" },
  });
  fireEvent.change(screen.getByLabelText(/time of day/i), {
    target: { value: "09:30" },
  });
  fireEvent.change(screen.getByLabelText(/timezone/i), {
    target: { value: "Europe/Amsterdam" },
  });
  fireEvent.click(screen.getByRole("button", { name: /save/i }));
  await waitFor(() => {
    expect(onSave).toHaveBeenCalledWith(
      expect.objectContaining({
        schedule: "30 9 * * *",
        timezone: "Europe/Amsterdam",
      }),
    );
  });
});

run("run now queues the selected routine", async () => {
  const { List } = await import(listPath);
  const onRun = vi.fn().mockResolvedValue("job_fixture");
  render(
    <List
      routines={[{ id: "rtn_fixture", name: "Review", enabled: true }]}
      onRun={onRun}
    />,
  );
  fireEvent.click(screen.getByRole("button", { name: /run now/i }));
  expect(onRun).toHaveBeenCalledWith("rtn_fixture");
});

run("webhook secret reveal once", async () => {
  const { Editor } = await import(editorPath);
  const secret = globalThis.crypto.randomUUID();
  const onSave = vi.fn().mockResolvedValue({ route_id: "new_route", secret });
  render(<Editor botId="bot_fixture" onSave={onSave} />);
  fireEvent.change(screen.getByLabelText(/name/i), {
    target: { value: "Webhook review" },
  });
  fireEvent.change(screen.getByLabelText(/instruction/i), {
    target: { value: "Review delivery." },
  });
  fireEvent.change(screen.getByLabelText(/^trigger/i), {
    target: { value: "webhook" },
  });
  fireEvent.click(screen.getByRole("button", { name: /save/i }));
  expect(await screen.findByText(secret)).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: /done|close/i }));
  expect(screen.queryByText(secret)).toBeNull();
});
