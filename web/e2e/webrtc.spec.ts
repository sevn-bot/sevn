import { readFileSync } from "node:fs";
import { expect, test } from "@playwright/test";
import { statePath } from "./global-setup.ts";

test("Chromium upgrades to WebRTC through sevn-link and Ping works", async ({
  page,
}) => {
  const { baseURL, token } = JSON.parse(readFileSync(statePath, "utf8")) as {
    baseURL: string;
    token: string;
  };
  await page.goto(`${baseURL}/auth/login?token=${encodeURIComponent(token)}`);
  await expect(page.getByTestId("transport")).toHaveText("webrtc", {
    timeout: 15_000,
  });
  await page.getByRole("button", { name: "Ping" }).click();
  await expect(page.getByText(/event #\d+ — system\.ping/).last()).toBeVisible({
    timeout: 10_000,
  });
});
