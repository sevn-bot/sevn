import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";

afterEach(cleanup);

test("a file preview is read on selection and a host refusal is shown", async () => {
  const path = "../../src/app/shell/FilesTab.tsx";
  const { FilesTab } = await import(path);
  const list = vi.fn().mockResolvedValue([
    { name: "summary.md", kind: "file", size: 9 },
    { name: "large.txt", kind: "file", size: 100 },
  ]);
  const read = vi
    .fn()
    .mockResolvedValueOnce("Done here")
    .mockRejectedValueOnce(new Error("File exceeds preview limit"));
  render(<FilesTab list={list} read={read} />);
  fireEvent.click(await screen.findByRole("button", { name: "summary.md" }));
  expect(await screen.findByText("Done here")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "large.txt" }));
  expect((await screen.findByRole("alert")).textContent).toContain(
    "preview limit",
  );
  expect(screen.queryByText("Done here")).toBeNull();
});
test("details mount optional sections only when the connected host offers them", async () => {
  const path = "../../src/app/shell/DetailsTab.tsx";
  const { DetailsTab } = await import(path);
  render(
    <DetailsTab
      bot={{
        id: "b",
        name: "Editor",
        runtime: "pydantic_ai",
        model: "local",
        instructions: "edit",
        avatar: "E",
      }}
      available={[]}
    />,
  );
  expect(screen.getByText("Editor")).toBeTruthy();
  expect(screen.queryByText(/MCP servers/i)).toBeNull();
  expect(screen.queryByText(/Routines/i)).toBeNull();
});
