import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { statePath } from "./global-setup.ts";

type SmokePage = {
  goto: (url: string) => Promise<unknown>;
  getByRole: (
    role: "button",
    options: { name: string },
  ) => { click: () => Promise<unknown> };
  getByText: (text: RegExp) => { last: () => unknown };
};

type ExpectVisible = (actual: unknown) => {
  toBeVisible: (options: { timeout: number }) => Promise<unknown>;
};

const nodeRequire = createRequire(import.meta.url);

async function runSmoke(page: SmokePage, expect: ExpectVisible): Promise<void> {
  const state = JSON.parse(readFileSync(statePath, "utf8")) as {
    baseURL: string;
    token: string;
  };
  await page.goto(
    `${state.baseURL}/auth/login?token=${encodeURIComponent(state.token)}`,
  );
  await expect(page.getByText(/^Waiting on you \(\d+\)$/)).toBeVisible({
    timeout: 10_000,
  });
  await expect(page.getByText(/^Updated \d{2}:\d{2}$/)).toBeVisible({
    timeout: 10_000,
  });
  await page.getByRole("button", { name: "Ping" }).click();
  await expect(page.getByText(/event #\d+ — system\.ping/).last()).toBeVisible({
    timeout: 10_000,
  });
}

if (process.env.VITEST) {
  const { test } = (await import("vitest")) as {
    test: (name: string, fn: () => Promise<void>) => void;
  };
  test("click Ping shows event # and a number", async () => {
    const playwrightPackage = "@playwright/test";
    const playwright = (await import(playwrightPackage)) as {
      chromium: {
        launch: () => Promise<{
          newPage: () => Promise<SmokePage>;
          close: () => Promise<void>;
        }>;
      };
      expect: ExpectVisible;
    };
    const { default: setup } = await import("./global-setup.ts");
    const { default: teardown } = await import("./global-teardown.ts");
    await setup();
    const browser = await playwright.chromium.launch();
    try {
      await runSmoke(await browser.newPage(), playwright.expect);
    } finally {
      await browser.close();
      await teardown();
    }
  });
} else {
  const playwrightPackage = ["@playwright", "test"].join("/");
  const playwright = nodeRequire(playwrightPackage) as {
    test: (
      name: string,
      fn: (args: { page: SmokePage }) => Promise<void>,
    ) => void;
    expect: ExpectVisible;
  };
  playwright.test("click Ping shows event # and a number", async ({ page }) => {
    await runSmoke(page, playwright.expect);
  });
}
