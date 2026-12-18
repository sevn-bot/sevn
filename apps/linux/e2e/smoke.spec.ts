/**
 * Plan 0072 D1, D4, D5, D8, W1.5: the built Linux app under WebDriver (`tauri-driver` +
 * WebKitWebDriver) inside `dbus-run-session -- xvfb-run`.
 *
 * Launch the app, pair it with a local `sevn serve` by short code (the host allows the app
 * origin `tauri://localhost`), see the host's bots, receive the native approval notification
 * with Open / Approve / Deny, and approve from it as an owner device (`pending.answer`).
 *
 * Run: `make test-linux-app-e2e` (Linux).
 */
import { execFileSync } from "node:child_process";
import { $, browser, expect } from "@wdio/globals";
import { APP_BINARY, red } from "./support/app.ts";
import {
  botNames,
  HOST_NAME,
  type Host,
  ownerShortCode,
  PROPOSED_BOT,
  requestApproval,
  sevn,
  startHost,
  stopHost,
  storedApproval,
  waitingPendingIds,
} from "./support/host.ts";
import {
  type NotificationServer,
  startNotificationServer,
} from "./support/notifications.ts";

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

const pageText = () => browser.execute(() => document.body.innerText);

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
      JSON.stringify({ op_id: crypto.randomUUID(), name: "Smoke bot" }),
    ]);
  });

  after(async () => {
    stopHost(host);
    await notifications?.stop();
  });

  it("loads the shared UI from tauri://localhost", async () => {
    const origin = await browser.execute(() => window.location.origin);
    expect(origin).toBe("tauri://localhost");
    await expect($("button=Add a host")).toBeDisplayed();
    // The app has no host of its own until it pairs with one.
    await expect($("h1=No hosts yet")).toBeDisplayed();
    expect(await pageText()).not.toMatch(/connecting|This host/);
  });

  it("pairs with a local host by short code and shows its bots", async () => {
    if (host === undefined) throw new Error("no host");
    await $("button=Pair your first host").click();
    await $("aria/Host address").setValue(`ws://${HOST_NAME}:${host.port}/ws`);
    await $("aria/Short code").setValue(ownerShortCode(host));
    await $("button=Pair").click();
    // Plain ws:// to a name needs the owner's explicit opt-in (plan 0055 D7).
    await $("//label[contains(., 'Allow plain ws://')]/input").click();
    await $("button=Pair").click();
    await expect($("p*=Paired with")).toBeDisplayed({ wait: 20_000 });
    await browser.execute(() => window.history.back());
    await expect($("button*=Smoke bot")).toBeDisplayed({ wait: 20_000 });
    expect(await pageText()).not.toMatch(/connecting|This host|No hosts yet/);
  });

  // WF: F1, the hidden window keeps its hosts and still notifies; F11, a notice offers Open
  // only, and the owner approves in the app on that host.
  red("WF")(
    "a hidden app notifies an approval; Open brings it up and it is approved there",
    async () => {
      if (host === undefined || notifications === undefined) {
        throw new Error("no host or notification server");
      }
      const server = notifications;
      execFileSync(APP_BINARY, ["--toggle"], {
        stdio: "ignore",
        timeout: 20_000,
      });
      await until(
        () => browser.execute(() => document.visibilityState),
        (state) => state === "hidden",
        "the window hidden",
      );
      const earlier = server.notices().length;
      requestApproval(host);
      const [pending] = await until(
        () => waitingPendingIds(host as Host),
        (ids) => ids.length === 1,
        "one waiting approval on the host",
      );
      const notices = await until(
        () =>
          server
            .notices()
            .slice(earlier)
            .filter((notice) => notice.actions.includes("open")),
        (found) => found.length > 0,
        "a native approval notification",
      );
      const notice = notices[0];
      if (notice === undefined) throw new Error("no notice");
      expect(notice.actions).toEqual(["open", "Open"]);
      expect(storedApproval(host, String(pending))).toEqual({
        status: "waiting",
        decision: null,
      });

      server.invoke(notice.id, "open");
      await until(
        () => browser.execute(() => document.visibilityState),
        (state) => state === "visible",
        "Open to bring the window up",
      );
      await $("//div[h2[starts-with(., 'Approvals')]]//li//button").click();
      const form = $("//form[contains(., 'Review proposed bot')]");
      await expect(form).toBeDisplayed({ wait: 20_000 });
      expect(storedApproval(host, String(pending)).status).toBe("waiting");
      await form.$("button=Approve").click();
      await until(
        () => waitingPendingIds(host as Host),
        (ids) => !ids.includes(String(pending)),
        "the approval answered in the app",
      );
      expect(storedApproval(host, String(pending))).toEqual({
        status: "resolved",
        decision: "approve",
      });
      expect(botNames(host)).toContain(PROPOSED_BOT);
    },
  );
});
