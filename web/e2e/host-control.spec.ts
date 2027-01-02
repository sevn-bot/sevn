import { readFileSync } from "node:fs";
import { expect, test } from "@playwright/test";
import { statePath } from "./global-setup.ts";

test("a loopback owner can update and audit a host permission", async ({
  page,
}) => {
  const state = JSON.parse(readFileSync(statePath, "utf8")) as {
    baseURL: string;
    token: string;
  };
  await page.goto(
    `${state.baseURL}/auth/login?token=${encodeURIComponent(state.token)}`,
  );
  await page.getByRole("button", { name: "Host control", exact: true }).click();
  const packages = page.getByRole("combobox", { name: /^Packages/ });
  await expect(packages).toHaveValue("ask");
  await packages.selectOption("never");
  await page.getByRole("button", { name: "Save host profile" }).click();
  await expect(page.getByText("Host profile saved.")).toBeVisible();
  await page.reload();
  await expect(packages).toHaveValue("never");
  const audit = page.getByRole("region", { name: "Audit log" });
  await expect(audit.getByText("control.set", { exact: true })).toBeVisible();
  await packages.selectOption("ask");
  await page.getByRole("button", { name: "Save host profile" }).click();
  await expect(page.getByText("Host profile saved.")).toBeVisible();
});
