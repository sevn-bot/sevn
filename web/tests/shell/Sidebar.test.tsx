import { cleanup, render, screen, within } from "@testing-library/react";
import { afterEach, expect } from "vitest";
import { red } from "../support/red.ts";

afterEach(cleanup);
const file = "../../src/app/shell/Sidebar.tsx";
const hosts = [
  {
    host_id: "local",
    name: "This host",
    reachable: true,
    bots: [{ id: "bot_1", name: "Watch", status: "waiting", waiting: 2 }],
  },
];
red("W2")(
  "groups bots by host, links Dashboard first, displays waiting and channel unread state",
  async () => {
    const { Sidebar } = await import(file);
    render(
      <Sidebar
        hosts={hosts}
        channels={[{ id: "channel_1", name: "Team", unread: true }]}
        scope="owner"
      />,
    );
    const links = screen.getAllByRole("link");
    expect(links[0]?.getAttribute("href")).toBe("/");
    const host = screen.getByRole("region", { name: "This host" });
    expect(within(host).getByText("Watch")).toBeTruthy();
    expect(within(host).getByLabelText(/2 waiting/i)).toBeTruthy();
    expect(
      screen.getByRole("link", { name: /Team.*unread/i }).getAttribute("href"),
    ).toBe("/channels/channel_1");
    expect(
      screen.getByRole("link", { name: "New bot" }).getAttribute("href"),
    ).toBe("/bots/new");
  },
);
red("W2")("omits mutation links from the read-only sidebar", async () => {
  const { Sidebar } = await import(file);
  render(<Sidebar hosts={hosts} channels={[]} scope="read_only" />);
  expect(screen.getByRole("link", { name: "Dashboard" })).toBeTruthy();
  expect(screen.queryByRole("link", { name: "New bot" })).toBeNull();
  expect(screen.queryByRole("button", { name: "New channel" })).toBeNull();
});
