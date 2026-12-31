import { defineConfig } from "@playwright/test";

export default defineConfig({
  testDir: ".",
  globalSetup: "./global-setup.ts",
  globalTeardown: "./global-teardown.ts",
  timeout: 30_000,
  // Both remote scenarios allow two minutes each, plus setup and teardown.
  globalTimeout: 360_000,
  outputDir: "../../.ignorelocal/playwright-output",
  use: {
    headless: true,
  },
});
