/**
 * Plan 0072 D1, D4, D5, D8, W1.5: the built Linux app under WebDriver (`tauri-driver` +
 * WebKitWebDriver) inside `dbus-run-session -- xvfb-run`.
 *
 * Launch the app, pair it with a local `sevn serve` by short code (the host allows the app
 * origin `tauri://localhost`), see the host's bots, receive the native approval notification
 * with Open / Approve / Deny, and approve from it as an owner device (`pending.answer`).
 *
 * Run: `pnpm -C apps/linux exec wdio run e2e/wdio.conf.ts` (W5 wires a make target and CI).
 * Marked tests run only with SEVN_RUN_MARKED=1 until W5.R removes the markers.
 */
import { $, browser, expect } from "@wdio/globals";
import {
  type Host,
  ownerShortCode,
  seedApproval,
  sevn,
  startHost,
  stopHost,
  waitingPendingIds,
} from "./support/host.ts";
import {
  type NotificationServer,
  startNotificationServer,
} from "./support/notifications.ts";

const red = (wave: string) => (name: string, fn: () => Promise<void>) =>
  (process.env.SEVN_RUN_MARKED === "1" ? it : it.skip)(
    `${name} [green after ${wave}]`,
    fn,
  );

async function until<T>(
  read: () => T | Promise<T>,
  ok: (value: T) => boolean,
  what: string,
  timeout = 20_000,
): Promise<T> {
  const deadline = Date.now() + timeout;
  let last = await read();
  while (!ok(last)) {
    if (Date.now() > deadline) {
      throw new Error(`timed out waiting for ${what}: ${JSON.stringify(last)}`);
    }
    await new Promise((resolve) => setTimeout(resolve, 200));
    last = await read();
  }
  return last;
}

describe("sevn Linux app", () => {
  let host: Host | undefined;
  let notifications: NotificationServer | undefined;

  before(async () => {
    notifications = await startNotificationServer();
    host = await startHost("smoke");
    // A bot to see after pairing (and, below, its waiting approval).
    sevn(host, [
      "probe",
      "call",
      "bots.create",
      JSON.stringify({ name: "Smoke bot" }),
    ]);
  });

  after(async () => {
    stopHost(host);
    await notifications?.stop();
  });

  red("W5")("loads the shared UI from tauri://localhost", async () => {
    const origin = await browser.execute(() => window.location.origin);
    expect(origin).toBe("tauri://localhost");
    await expect($("button=Add a host")).toBeDisplayed();
  });

  red("W5")(
    "pairs with a local host by short code and shows its bots",
    async () => {
      if (host === undefined) throw new Error("no host");
      await $("button=Add a host").click();
      await $("aria/Host address").setValue(`ws://127.0.0.1:${host.port}/ws`);
      await $("aria/Short code").setValue(ownerShortCode(host));
      await $("button=Pair").click();
      await expect($("*=Paired with")).toBeDisplayed({ wait: 20_000 });
      await browser.execute(() => window.history.back());
      await expect($("*=Smoke bot")).toBeDisplayed({ wait: 20_000 });
    },
  );

  red("W5")(
    "shows an approval as a native notification and approves from it",
    async () => {
      if (host === undefined || notifications === undefined) {
        throw new Error("no host or notification server");
      }
      const server = notifications;
      seedApproval(host);
      const [pending] = await until(
        () => waitingPendingIds(host as Host),
        (ids) => ids.length === 1,
        "one waiting approval on the host",
      );
      const notices = await until(
        () =>
          server
            .notices()
            .filter((notice) => notice.actions.includes("approve")),
        (found) => found.length > 0,
        "a native approval notification",
      );
      const notice = notices[0];
      if (notice === undefined) throw new Error("no notice");
      const keys = notice.actions.filter((_, index) => index % 2 === 0);
      expect(keys).toEqual(["open", "approve", "deny"]);
      expect(notice.actions).toContain("Approve");
      expect(notice.summary.trim()).not.toBe("");

      server.invoke(notice.id, "approve");
      await until(
        () => waitingPendingIds(host as Host),
        (ids) => !ids.includes(String(pending)),
        "the approval answered from the notification",
      );
    },
  );
});
