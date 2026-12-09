import { readFileSync } from "node:fs";
import { expect, test } from "@playwright/test";
import { statePath } from "./global-setup.ts";

test("the dashboard stays accessible in a narrow shell with reversible panels", async ({
  page,
}) => {
  test.skip(process.env.SEVN_RUN_MARKED !== "1", "green after W2");
  const { baseURL, token } = JSON.parse(readFileSync(statePath, "utf8")) as {
    baseURL: string;
    token: string;
  };
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto(`${baseURL}/auth/login?token=${encodeURIComponent(token)}`);
  await expect(
    page.getByRole("main").getByText(/^Waiting on you \(\d+\)$/),
  ).toBeVisible();
  await page.getByRole("button", { name: "Open navigation" }).click();
  await expect(
    page.getByRole("link", { name: "Dashboard", exact: true }),
  ).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(
    page.getByRole("link", { name: "Dashboard", exact: true }),
  ).toBeHidden();
  await page.getByRole("button", { name: "Open right panel" }).click();
  await expect(
    page.getByRole("complementary", { name: "Right panel" }),
  ).toBeVisible();
});

test("the channel shows which member received a mention and its report", async ({
  page,
}) => {
  test.skip(process.env.SEVN_RUN_MARKED !== "1", "green after W6");
  const { baseURL, token } = JSON.parse(readFileSync(statePath, "utf8")) as {
    baseURL: string;
    token: string;
  };
  await page.goto(`${baseURL}/auth/login?token=${encodeURIComponent(token)}`);
  for (const name of ["Channel lead", "Channel writer"]) {
    await page.goto(baseURL);
    await page.getByRole("button", { name: "Create bot" }).click();
    await page.getByRole("textbox", { name: "Name", exact: true }).fill(name);
    await page.getByRole("button", { name: "Create", exact: true }).click();
    await expect(page.getByRole("textbox", { name: "Message" })).toBeVisible();
  }
  await page.goto(baseURL);
  await page.getByRole("button", { name: "New channel" }).click();
  await page.getByRole("textbox", { name: "Channel name" }).fill("Copy review");
  await page.getByLabel("Channel lead", { exact: true }).check();
  await page.getByLabel("Channel writer", { exact: true }).check();
  await page.getByRole("button", { name: "Create channel" }).click();
  await page
    .getByRole("textbox", { name: "Message" })
    .fill("@Channel writer review the summary");
  await page.getByRole("button", { name: "Send" }).click();
  await expect(page.getByLabel(/routed to Channel writer/i)).toBeVisible();
  await expect(page.getByLabel(/report from Channel writer/i)).toBeVisible();
});
