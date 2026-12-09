import { execFileSync } from "node:child_process";
import { readFileSync } from "node:fs";
import path from "node:path";
import { expect, test } from "@playwright/test";
import { statePath } from "./global-setup.ts";

test("edits a proposed bot and saves the owner's approved profile", async ({
  page,
}) => {
  const state = JSON.parse(readFileSync(statePath, "utf8")) as {
    home: string;
    baseURL: string;
    token: string;
  };
  const ids = JSON.parse(
    execFileSync(
      "uv",
      ["run", "python", "web/e2e/support/seed_bot_review.py", state.home],
      {
        cwd: path.resolve(import.meta.dirname, "../.."),
        encoding: "utf8",
        env: {
          ...process.env,
          SEVN_WORKSPACES: path.join(state.home, "workspaces"),
          SEVN_SECRETS__BACKEND: "age-file",
        },
      },
    ),
  ) as { bot: string; agent: string };
  await page.goto(
    `${state.baseURL}/auth/login?token=${encodeURIComponent(state.token)}`,
  );
  await page.goto(`${state.baseURL}/bots/${ids.bot}/agents/${ids.agent}`);
  const form = page.locator("form").filter({ hasText: "Review proposed bot" });
  await expect(form.getByLabel("Name", { exact: true })).toHaveValue(
    "Proposed child",
  );
  await expect(form.getByLabel("Skills", { exact: true })).toHaveValue("pdf");
  await expect(
    page.getByRole("button", { name: "Approve", exact: true }),
  ).toHaveCount(1);
  await form.getByLabel("Name", { exact: true }).fill("Owner-reviewed child");
  await form.getByRole("button", { name: "Approve", exact: true }).click();
  await expect(form).toHaveCount(0);
  await page.goto(state.baseURL);
  await expect(
    page.getByText("Owner-reviewed child", { exact: true }).first(),
  ).toBeVisible();
});
