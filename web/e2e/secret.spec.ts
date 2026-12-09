import { type ChildProcess, spawn } from "node:child_process";
import { randomBytes } from "node:crypto";
import { once } from "node:events";
import { mkdtemp, readFile, rm } from "node:fs/promises";
import { createServer } from "node:net";
import { tmpdir } from "node:os";
import path from "node:path";
import { expect, test } from "@playwright/test";

const repo = path.resolve(import.meta.dirname, "../..");

async function port(): Promise<number> {
  const server = createServer().listen(0, "127.0.0.1");
  await once(server, "listening");
  const address = server.address();
  if (!address || typeof address === "string")
    throw new Error("fixture port unavailable");
  await new Promise<void>((done) => server.close(() => done()));
  return address.port;
}

async function ready(
  base: string,
  home: string,
  child: ChildProcess,
): Promise<string> {
  for (
    let attempt = 0;
    attempt < 150 && child.exitCode === null;
    attempt += 1
  ) {
    try {
      const token = (
        await readFile(path.join(home, "run", "token"), "utf8")
      ).trim();
      const response = await fetch(
        `${base}/auth/login?token=${encodeURIComponent(token)}`,
        {
          redirect: "manual",
          signal: AbortSignal.timeout(250),
        },
      );
      if (response.status === 303 && response.headers.has("set-cookie"))
        return token;
    } catch {
      // The isolated fixture is still starting.
    }
    await new Promise((resolve) => setTimeout(resolve, 100));
  }
  throw new Error("secret fixture host did not become ready");
}

test("save a bot-requested secret without publishing the value [green after W5]", async ({
  page,
  browser,
}) => {
  test.skip(process.env.SEVN_RUN_MARKED !== "1", "green after W5");
  test.setTimeout(60_000);
  const chosen = await port();
  const home = await mkdtemp(path.join(tmpdir(), "sevn-0040-e2e-"));
  const base = `http://127.0.0.1:${chosen}`;
  const child = spawn(
    "uv",
    [
      "run",
      "python",
      "web/e2e/support/secret_fixture.py",
      "serve",
      "--home",
      home,
      "--host",
      "127.0.0.1",
      "--port",
      String(chosen),
    ],
    {
      cwd: repo,
      detached: true,
      stdio: "ignore",
      env: {
        ...process.env,
        SEVN_HOME: home,
        SEVN_WEB_DIST: path.join(repo, "web/dist"),
        SEVN_WORKSPACES: path.join(home, "workspaces"),
        SEVN_SECRETS__BACKEND: "age-file",
        SEVN_DEV: "1",
        SEVN_TEST_MODEL: "echo",
      },
    },
  );
  const observer = await browser.newContext();
  try {
    const token = await ready(base, home, child);
    const login = `${base}/auth/login?token=${encodeURIComponent(token)}`;
    const observerPage = await observer.newPage();
    const value = randomBytes(24).toString("base64url");
    const traffic: string[] = [];
    for (const tab of [page, observerPage]) {
      tab.on("websocket", (socket) =>
        socket.on("framereceived", ({ payload }) => {
          traffic.push(String(payload));
        }),
      );
    }
    await observerPage.goto(login);
    await page.goto(login);
    await page.getByRole("button", { name: "Create bot" }).click();
    await page
      .getByRole("textbox", { name: "Name" })
      .fill("Secret fixture bot");
    await page.getByRole("button", { name: "Create" }).click();
    const message = page.getByRole("textbox", { name: "Message" });
    if (!(await message.isVisible()))
      await page.getByText("Secret fixture bot").click();
    await message.fill("Ask me for a key");
    await page.getByRole("button", { name: "Send" }).click();
    await expect(page.getByLabel("Demo key")).toBeVisible({ timeout: 5000 });
    await page.getByLabel("Demo key").fill(value);
    await page.getByRole("button", { name: "Save securely" }).click();
    await expect(page.getByText("Fixture key saved")).toBeVisible();
    expect(traffic.length).toBeGreaterThan(0);
    expect(traffic.some((frame) => frame.includes(value))).toBe(false);
    const stored = await page.evaluate(async (secret) => {
      for (const { name } of await indexedDB.databases()) {
        if (!name) continue;
        const database = await new Promise<IDBDatabase>((resolve, reject) => {
          const request = indexedDB.open(name);
          request.onsuccess = () => resolve(request.result);
          request.onerror = () => reject(request.error);
        });
        try {
          for (const store of database.objectStoreNames) {
            const entries = await new Promise<unknown[]>((resolve, reject) => {
              const request = database
                .transaction(store)
                .objectStore(store)
                .getAll();
              request.onsuccess = () => resolve(request.result);
              request.onerror = () => reject(request.error);
            });
            if (JSON.stringify(entries).includes(secret)) return true;
          }
        } finally {
          database.close();
        }
      }
      return false;
    }, value);
    expect(stored).toBe(false);
  } finally {
    await observer.close();
    if (child.pid && child.exitCode === null) {
      const exited = once(child, "exit");
      process.kill(-child.pid, "SIGTERM");
      await exited;
    }
    await rm(home, { recursive: true, force: true });
  }
});
