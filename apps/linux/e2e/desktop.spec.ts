/**
 * Plan 0072 WF, the findings that need the real app (decisions in the wave plan's WF table):
 * F7 `target=_blank` links open through the OpenURI portal, https (and http to loopback) only;
 * F6 a tray host that starts after the app still gets the icon, with the latest status;
 * F2 Pause clicks while the tray is being updated never hang the app.
 *
 * Run: `make test-linux-app-e2e` (Linux).
 */
import { execFileSync } from "node:child_process";
import { $, browser, expect } from "@wdio/globals";
import { red } from "./support/app.ts";
import {
  type FakeWatcher,
  type OpenUriPortal,
  startOpenUriPortal,
  startWatcher,
} from "./support/desktop.ts";

const sleep = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms));

async function until<T>(
  read: () => T | Promise<T>,
  ok: (value: T) => boolean,
  what: string,
  timeout = 15_000,
): Promise<T> {
  const deadline = Date.now() + timeout;
  let last = await read();
  while (!ok(last)) {
    if (Date.now() > deadline) {
      throw new Error(`timed out waiting for ${what}: ${JSON.stringify(last)}`);
    }
    await sleep(200);
    last = await read();
  }
  return last;
}

/** A D3 command from the page, as the shared UI sends it. */
function invoke(cmd: string, args: Record<string, unknown>): Promise<unknown> {
  return browser.execute(
    (command: string, body: Record<string, unknown>) =>
      (
        window as unknown as {
          __TAURI_INTERNALS__: {
            invoke: (c: string, a: unknown) => Promise<unknown>;
          };
        }
      ).__TAURI_INTERNALS__.invoke(command, body),
    cmd,
    args,
  );
}

/** Whether the page answers within `ms` (a hung main thread does not). */
async function answers(ms = 10_000): Promise<boolean> {
  return Promise.race([
    browser.execute(() => 1).then(() => true),
    sleep(ms).then(() => false),
  ]).catch(() => false);
}

describe("sevn Linux app on the desktop", () => {
  let portal: OpenUriPortal | undefined;
  let watcher: FakeWatcher | undefined;
  let hung = false;

  before(async () => {
    await expect($("button=Add a host")).toBeDisplayed({ wait: 20_000 });
  });

  after(async () => {
    if (hung) {
      // A deadlocked app would hold the session open.
      execFileSync("pkill", ["-9", "-x", "sevn-app"]);
    }
    await portal?.stop();
    await watcher?.stop();
  });

  red("WF")(
    "F7: a target=_blank link opens https and loopback http through the OpenURI portal, nothing else",
    async () => {
      portal = await startOpenUriPortal();
      const links = [
        "https://example.invalid/a?x=1",
        "file:///etc/passwd",
        "javascript:alert(1)",
        "sevn://oauth/callback?code=x",
        "http://example.invalid/plain",
        "http://127.0.0.1:8787/local",
        "https://example.invalid/fence",
      ];
      await browser.execute((hrefs: string[]) => {
        hrefs.forEach((href, index) => {
          const a = document.createElement("a");
          a.href = href;
          a.target = "_blank";
          a.rel = "noreferrer";
          a.id = `wf-link-${index}`;
          a.textContent = `link ${index}`;
          a.style.cssText = `position:fixed;top:${index * 24}px;left:0;z-index:9999;background:#fff;color:#000`;
          document.body.append(a);
        });
      }, links);
      for (let index = 0; index < links.length; index += 1) {
        await $(`#wf-link-${index}`).click();
        await sleep(200);
      }
      const open = portal;
      await until(
        () => open.uris(),
        (uris) => uris.includes("https://example.invalid/fence"),
        "the last https link at the OpenURI portal",
      );
      await sleep(1000);
      expect([...open.uris()].sort()).toEqual(
        [
          "http://127.0.0.1:8787/local",
          "https://example.invalid/a?x=1",
          "https://example.invalid/fence",
        ].sort(),
      );
      expect(await browser.getWindowHandles()).toHaveLength(1);
      expect(await browser.execute(() => window.location.origin)).toBe(
        "tauri://localhost",
      );
      await browser.execute(() => {
        for (const a of document.querySelectorAll("[id^=wf-link-]")) a.remove();
      });
    },
  );

  red("WF")(
    "F6: a tray host that starts after the app gets the icon with the latest status",
    async () => {
      await invoke("tray_set", { status: "all", waiting: 3 });
      watcher = await startWatcher(false);
      const late = watcher;
      await sleep(1500);
      expect(late.items()).toEqual([]);
      late.registerHost();
      await until(
        () => late.items(),
        (items) => items.length > 0,
        "the app's StatusNotifierItem",
      );
      const item = await late.item();
      expect(await item.label()).toBe("3");
      expect((await item.menu())[0]?.label).toBe(
        "sevn: all hosts reachable, 3 waiting",
      );
    },
  );

  red("WF")(
    "F2: Pause clicks while the tray updates never hang the app",
    async () => {
      // A fresh app that finds the tray host at start, so this needs no F6.
      watcher?.registerHost();
      watcher ??= await startWatcher(true);
      const bar = watcher;
      const before = bar.items().length;
      await browser.reloadSession();
      await until(
        () => bar.items().length,
        (count) => count > before,
        "the restarted app's StatusNotifierItem",
      );
      const item = await bar.item();
      const pause = (await item.menu()).find((entry) =>
        entry.label?.startsWith("Pause"),
      );
      if (pause === undefined) throw new Error("no Pause item");
      await browser.execute(() => {
        const w = window as unknown as {
          __n: number;
          __stop: boolean;
          __TAURI_INTERNALS__: {
            invoke: (c: string, a: unknown) => Promise<unknown>;
          };
        };
        w.__n = 0;
        w.__stop = false;
        const go = (): void => {
          void w.__TAURI_INTERNALS__
            .invoke("tray_set", { status: "all", waiting: w.__n % 5 })
            .then(() => {
              w.__n += 1;
              if (!w.__stop) go();
            });
        };
        go();
      });
      for (let round = 0; round < 10; round += 1) {
        for (let click = 0; click < 20; click += 1) {
          void item.click(pause.id).catch(() => undefined);
          await sleep(25);
        }
        if (!(await answers())) {
          hung = true;
          throw new Error(
            `the app stopped answering after ${(round + 1) * 20} Pause clicks`,
          );
        }
      }
      const calls = await browser.execute(() => {
        const w = window as unknown as { __n: number; __stop: boolean };
        w.__stop = true;
        return w.__n;
      });
      expect(calls).toBeGreaterThan(0);
      // The tray still works: one more click flips Pause.
      await sleep(500);
      const state = (await item.menu()).find((e) => e.id === pause.id)?.state;
      await item.click(pause.id);
      await until(
        async () => (await item.menu()).find((e) => e.id === pause.id)?.state,
        (next) => next !== state,
        "Pause to flip after the flood",
      );
    },
  );
});
