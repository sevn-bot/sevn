import { readFileSync } from "node:fs";
import { expect, test } from "@playwright/test";
import { statePath } from "./global-setup.ts";

// Plan 0060 D5/D6 (W3): a bot's browser shows in the right panel's "Browser" tab.
test("the right panel shows the bot's browser view with take control", async ({
  page,
}) => {
  const { baseURL, token } = JSON.parse(readFileSync(statePath, "utf8")) as {
    baseURL: string;
    token: string;
  };
  await page.goto(`${baseURL}/auth/login?token=${encodeURIComponent(token)}`);
  await page.goto(baseURL);
  await page.getByRole("button", { name: "Create bot" }).click();
  await page
    .getByRole("textbox", { name: "Name", exact: true })
    .fill("Browser viewer");
  await page.getByRole("button", { name: "Create", exact: true }).click();
  await expect(page.getByRole("textbox", { name: "Message" })).toBeVisible();
  // Wide windows start with the panel open; narrow ones start with it closed.
  const toggle = page.getByRole("button", {
    name: /^(Open|Close) right panel$/,
  });
  if ((await toggle.getAttribute("aria-expanded")) === "false")
    await toggle.click();
  const panel = page.getByRole("complementary", { name: "Right panel" });
  await expect(panel).toBeVisible();
  await panel.getByRole("tab", { name: "Computer" }).click();
  await panel.getByRole("button", { name: "Browser" }).click();
  const view = panel.getByRole("region", { name: "Browser view" });
  await expect(view).toBeVisible();
  await expect(view.locator("canvas")).toHaveCount(1);
  await expect(
    view.getByRole("button", { name: "Take control" }),
  ).toBeVisible();
});
