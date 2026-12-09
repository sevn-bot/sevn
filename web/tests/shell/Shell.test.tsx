import {
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "@testing-library/react";
import { afterEach, expect } from "vitest";
import { red } from "../support/red.ts";

afterEach(() => {
  cleanup();
  localStorage.clear();
});

const file = "../../src/app/shell/Shell.tsx";
async function mount(route: string) {
  const { Shell } = await import(file);
  return render(
    <Shell
      path={route}
      sidebar={<nav aria-label="Fleet">Navigation</nav>}
      panel={<div>Bot details</div>}
    >
      <p>Conversation</p>
    </Shell>,
  );
}

red("W2")(
  "puts navigation, current view and details in separate accessible panes",
  async () => {
    await mount("/bots/one");
    expect(screen.getByRole("navigation", { name: "Fleet" })).toBeTruthy();
    expect(
      within(screen.getByRole("main")).getByText("Conversation"),
    ).toBeTruthy();
    expect(
      within(
        screen.getByRole("complementary", { name: "Right panel" }),
      ).getByText("Bot details"),
    ).toBeTruthy();
  },
);

red("W2")(
  "restores right panel visibility per route and ignores shortcuts while typing",
  async () => {
    const initial = await mount("/bots/one");
    fireEvent.keyDown(document.body, { key: "]" });
    expect(
      screen.queryByRole("complementary", { name: "Right panel" }),
    ).toBeNull();
    initial.unmount();
    const next = await mount("/bots/two");
    expect(
      screen.getByRole("complementary", { name: "Right panel" }),
    ).toBeTruthy();
    const input = document.createElement("textarea");
    document.body.append(input);
    try {
      fireEvent.keyDown(input, { key: "]" });
      expect(
        screen.getByRole("complementary", { name: "Right panel" }),
      ).toBeTruthy();
    } finally {
      input.remove();
    }
    next.unmount();
    await mount("/bots/one");
    expect(
      screen.queryByRole("complementary", { name: "Right panel" }),
    ).toBeNull();
  },
);
