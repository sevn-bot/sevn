import { createElement } from "react";
import { afterEach, expect, test } from "vitest";
import {
  setPlatformForTest,
  tauriPlatform,
} from "../../src/client/platform.ts";
import { loadComponent } from "../support/components.ts";
import { nativeBackend } from "../support/native.ts";

/**
 * Plan 0072 D5, W5.R: Settings → Devices "This app" shows the bind lines the desktop needs.
 * Hyprland fires a portal shortcut only through a `global` bind, so in portal mode the card
 * shows the two lines `hotkey_status` adds there, and nothing on other desktops.
 */

const HYPRLAND_GLOBAL = "bind = SUPER SHIFT, S, global, bot.sevn.app:toggle";
const OMARCHY_GLOBAL =
  'hl.unbind("SUPER + SHIFT + S")\nhl.bind("SUPER + SHIFT + S", hl.dsp.global("bot.sevn.app:toggle"))';

afterEach(async () => {
  const testing = await import("@testing-library/react");
  testing.cleanup();
  setPlatformForTest(null);
});

async function renderCard(status: Record<string, string>) {
  const backend = nativeBackend();
  backend.results.set("autostart_get", false);
  backend.results.set("hotkey_status", status);
  setPlatformForTest(tauriPlatform(backend.invoke, backend.listen));
  const testing = await import("@testing-library/react");
  const AppSettingsCard = await loadComponent(
    "../../src/app/devices/AppSettingsCard.tsx",
    "AppSettingsCard",
  );
  const { container } = testing.render(createElement(AppSettingsCard));
  // The card shows the hotkey once `hotkey_status` has answered.
  await testing.screen.findByText(
    status.mode === "fallback" ? /Add one that runs/ : /shows or hides sevn/,
  );
  return {
    text: () => container.textContent ?? "",
    /** Every bind line shown, under its label. */
    binds: () =>
      Array.from(container.querySelectorAll("pre"), (pre) => [
        pre.previousElementSibling?.textContent,
        pre.textContent,
      ]),
  };
}

test("portal mode under Hyprland shows both global bind lines", async () => {
  const card = await renderCard({
    mode: "portal",
    hyprland_global: HYPRLAND_GLOBAL,
    omarchy_global: OMARCHY_GLOBAL,
  });
  expect(card.text()).toContain("through the desktop portal");
  expect(card.binds()).toEqual([
    ["Hyprland (hyprland.conf)", HYPRLAND_GLOBAL],
    ["Omarchy (~/.config/hypr/bindings.lua)", OMARCHY_GLOBAL],
  ]);
});

test.each([
  ["portal", "through the desktop portal"],
  ["x11", "shows or hides sevn."],
])("%s mode elsewhere needs no bind line", async (mode, sentence) => {
  const card = await renderCard({ mode });
  expect(card.text()).toContain(sentence);
  expect(card.text()).not.toContain("Hyprland");
  expect(card.binds()).toEqual([]);
});

test("fallback mode shows the --toggle binds, not the global ones", async () => {
  const card = await renderCard({
    mode: "fallback",
    hyprland: "bind = SUPER SHIFT, S, exec, sevn-app --toggle",
    omarchy: "o.bind(1)",
    gnome: "Settings → Keyboard",
  });
  expect(card.binds()).toEqual([
    [
      "Hyprland (hyprland.conf)",
      "bind = SUPER SHIFT, S, exec, sevn-app --toggle",
    ],
    ["Omarchy (~/.config/hypr/bindings.lua)", "o.bind(1)"],
    ["GNOME", "Settings → Keyboard"],
  ]);
  expect(card.text()).not.toContain("bot.sevn.app:toggle");
});
