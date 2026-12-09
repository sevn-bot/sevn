import { expect } from "vitest";
import { red } from "../support/red.ts";

red("W2")(
  "channel IDs round-trip and the new bot path never resolves as a bot named new",
  async () => {
    const routes = await import("../../src/app/routes.ts");
    expect(routes.channelFromPath(routes.channelPath("team/a"))).toBe("team/a");
    expect(routes.routeFromPath("/bots/new").botId).toBeNull();
    expect(routes.newBotPath).toBe("/bots/new");
    expect(routes.isShellPath("/brief")).toBe(false);
    expect(routes.isShellPath("/share/id/code")).toBe(false);
    expect(routes.isShellPath("/bots/a/agents/b")).toBe(true);
  },
);
