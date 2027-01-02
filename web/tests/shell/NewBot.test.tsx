import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, vi } from "vitest";
import { red } from "../support/red.ts";

afterEach(cleanup);

red("W4")("a new bot remains an editable draft until Create", async () => {
  const path = "../../src/app/shell/NewBot.tsx";
  const { NewBot } = await import(path);
  const draft = vi.fn().mockResolvedValue({
    name: "Reviewer",
    instructions: "Review changes",
    main_job: "PR review",
  });
  const create = vi.fn().mockResolvedValue({ id: "bot_review" });
  render(<NewBot draft={draft} create={create} />);
  fireEvent.change(
    screen.getByRole("textbox", { name: /what should this bot do/i }),
    { target: { value: "Review PRs" } },
  );
  fireEvent.click(screen.getByRole("button", { name: /draft/i }));
  const name = await screen.findByDisplayValue("Reviewer");
  expect(create).not.toHaveBeenCalled();
  fireEvent.change(name, { target: { value: "Code reviewer" } });
  fireEvent.click(screen.getByRole("button", { name: "Create" }));
  await vi.waitFor(() => expect(create).toHaveBeenCalled());
  expect(create.mock.calls[0]?.[0]).toMatchObject({ name: "Code reviewer" });
});
