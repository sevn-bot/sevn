import { readFileSync } from "node:fs";
import { expect, test } from "@playwright/test";
import { statePath } from "./global-setup.ts";

// Plan 0075 W4.1: on a dev host with the test-pattern screen source, Chromium
// renders video frames from the WebRTC video track.
test("computer panel shows test-pattern video frames", async ({ page }) => {
  test.skip(process.env.SEVN_RUN_MARKED !== "1", "green after W4");
  const { baseURL, token } = JSON.parse(readFileSync(statePath, "utf8")) as {
    baseURL: string;
    token: string;
  };
  await page.goto(`${baseURL}/auth/login?token=${encodeURIComponent(token)}`);
  await page.goto(baseURL);
  await page.getByRole("button", { name: "Create bot" }).click();
  await page
    .getByRole("textbox", { name: "Name", exact: true })
    .fill("Screen viewer");
  await page.getByRole("button", { name: "Create", exact: true }).click();
  await expect(page.getByRole("textbox", { name: "Message" })).toBeVisible();
  const toggle = page.getByRole("button", {
    name: /^(Open|Close) right panel$/,
  });
  if ((await toggle.getAttribute("aria-expanded")) === "false") {
    await toggle.click();
  }
  const panel = page.getByRole("complementary", { name: "Right panel" });
  await panel.getByRole("tab", { name: "Computer" }).click();
  await panel.getByRole("button", { name: "Expand" }).click();
  const video = panel.getByLabel("Live screen");
  await expect(video).toBeVisible();
  await page.waitForFunction(
    () => {
      const element = document.querySelector("video");
      return element !== null && element.readyState >= 2;
    },
    undefined,
    { timeout: 20_000 },
  );
  const frames = await page.evaluate(
    () =>
      new Promise<number>((resolve) => {
        const element = document.querySelector("video") as
          | (HTMLVideoElement & {
              requestVideoFrameCallback?: (callback: () => void) => number;
            })
          | null;
        if (element === null) {
          resolve(0);
          return;
        }
        let count = 0;
        const onFrame = () => {
          count += 1;
          if (count >= 2) {
            resolve(count);
            return;
          }
          element.requestVideoFrameCallback?.(onFrame);
        };
        if (element.requestVideoFrameCallback !== undefined) {
          element.requestVideoFrameCallback(onFrame);
        } else {
          resolve(0);
        }
        setTimeout(() => resolve(count), 5000);
      }),
  );
  expect(frames).toBeGreaterThanOrEqual(2);
});
