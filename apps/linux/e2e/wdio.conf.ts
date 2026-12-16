/**
 * Plan 0072 W1.5: WebdriverIO against the built app through `tauri-driver` (the runner the
 * Tauri 2 docs use). Run it with `make test-linux-app-e2e`, which wraps it in
 * `dbus-run-session -- xvfb-run -a` so the app, the Secret Service and the fake notification
 * server share one session bus, with a test keyring.
 *
 * Needs these apps/linux devDependencies: @wdio/cli, @wdio/local-runner,
 * @wdio/mocha-framework, @wdio/spec-reporter, @wdio/globals and webdriverio (10.2.0),
 * dbus-next (0.10.2) and @types/mocha; the debug binary (`pnpm tauri build --debug
 * --no-bundle`); and `tauri-driver` (`cargo install tauri-driver --version 2.2.0 --locked`).
 */
import { type ChildProcess, spawn } from "node:child_process";
import { homedir } from "node:os";
import path from "node:path";
import { clearAppKeyring } from "./support/keyring.ts";

const app =
  process.env.SEVN_APP_BINARY ??
  path.resolve(
    import.meta.dirname,
    process.env.CARGO_TARGET_DIR ?? "../src-tauri/target",
    "debug",
    "sevn-app",
  );

let driver: ChildProcess | undefined;

export const config = {
  runner: "local",
  specs: ["./smoke.spec.ts"],
  maxInstances: 1,
  hostname: "127.0.0.1",
  port: 4444,
  capabilities: [
    {
      maxInstances: 1,
      browserName: "wry",
      // WebKitWebDriver speaks classic WebDriver only; it refuses a session that asks for BiDi.
      "wdio:enforceWebDriverClassic": true,
      "tauri:options": { application: app },
    },
  ],
  logLevel: "warn",
  framework: "mocha",
  reporters: ["spec"],
  mochaOpts: { ui: "bdd", timeout: 120_000 },
  beforeSession: async () => {
    await clearAppKeyring();
    const binary =
      process.env.TAURI_DRIVER ??
      path.join(homedir(), ".cargo", "bin", "tauri-driver");
    driver = spawn(binary, [], {
      stdio: [null, process.stdout, process.stderr],
    });
  },
  afterSession: () => {
    driver?.kill();
  },
};
