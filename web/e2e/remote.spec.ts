import { expect, test } from "@playwright/test";
import {
  REMOTE_HOSTNAME,
  type RemoteStack,
  startRemoteStack,
} from "./support/remote.ts";
import { probe, RESOLVER_ARGS } from "./support/twohosts.ts";

/**
 * Plan 0080 W1.5 / W6: a local Miniflare edge with relay-only ICE (local TURN server), a host
 * running sevn-link's edge client, and the SPA served from another origin pair and chat.
 */
test.use({ launchOptions: { args: RESOLVER_ARGS } });

test.describe("remote access over the edge", () => {
  test.setTimeout(120_000);
  let stack: RemoteStack | undefined;
  let botId = "";
  const botName = "Remote bot";

  test.beforeAll(async () => {
    const started = await startRemoteStack("remote");
    stack = started;
    const bot = probe(started.host, "bots.create", {
      name: botName,
      op_id: "op_0080_remote_bot",
    }) as { id?: string };
    botId = bot.id ?? "";
    expect(botId).toBeTruthy();
  });

  test.afterAll(async () => {
    await stack?.stop();
    stack = undefined;
  });

  async function pair(
    page: import("@playwright/test").Page,
    opId: string,
  ): Promise<void> {
    if (stack === undefined) {
      throw new Error("remote stack did not start");
    }
    const hostDirectUrl = `ws://${REMOTE_HOSTNAME}:${stack.host.port}/ws`;
    const ticket = probe(stack.host, "pairing.start", {
      scope: "member",
      direct_url: hostDirectUrl,
      op_id: opId,
    }) as { short_code?: string };
    expect(ticket.short_code).toBeTruthy();
    await page.goto(`${stack.spaUrl}/pairing`);
    await page.getByLabel("Host address").fill(hostDirectUrl);
    await page.getByLabel("Short code").fill(ticket.short_code ?? "");
    await page.getByLabel("Edge URL (optional)").fill(stack.edgeUrl);
    await page.getByRole("button", { name: "Pair" }).click();
    await page.getByLabel("Allow plain ws:// for this host").check();
    await page.getByRole("button", { name: "Pair" }).click();
    await expect(page.getByText(/^Paired with /)).toBeVisible({
      timeout: 20_000,
    });
    // Pairing needed the direct path; from here make it unreachable so this test exercises
    // the direct-first fallback into the edge.
    await page.evaluate(async (hostId) => {
      const db = await new Promise<IDBDatabase>((resolve, reject) => {
        const request = indexedDB.open("sevn", 1);
        request.onsuccess = () => resolve(request.result);
        request.onerror = () => reject(request.error);
      });
      await new Promise<void>((resolve, reject) => {
        const transaction = db.transaction("profiles", "readwrite");
        const store = transaction.objectStore("profiles");
        const request = store.get(hostId);
        request.onsuccess = () => {
          const profile = request.result as Record<string, unknown>;
          profile.direct_url = "ws://127.0.0.1:65533/ws";
          store.put(profile);
        };
        transaction.oncomplete = () => resolve();
        transaction.onerror = () => reject(transaction.error);
      });
      db.close();
    }, stack.hostId);
  }

  test("another-origin SPA pairs and chats through the edge with relay-only ICE", async ({
    page,
  }) => {
    if (stack === undefined) {
      throw new Error("remote stack did not start");
    }
    const sockets: string[] = [];
    page.on("websocket", (socket) => {
      sockets.push(socket.url());
    });
    await pair(page, "op_0080_pair");
    const stored = (await page.evaluate(async () => {
      const db = await new Promise<IDBDatabase>((resolve, reject) => {
        const request = indexedDB.open("sevn", 1);
        request.onsuccess = () => resolve(request.result);
        request.onerror = () => reject(request.error);
      });
      const rows = await new Promise<Record<string, unknown>[]>(
        (resolve, reject) => {
          const transaction = db.transaction("profiles", "readonly");
          const request = transaction.objectStore("profiles").getAll();
          request.onsuccess = () =>
            resolve(request.result as Record<string, unknown>[]);
          request.onerror = () => reject(request.error);
        },
      );
      db.close();
      return rows.map((row) => ({
        host_id: row.host_id,
        transport: row.transport,
        edge_url: row.edge_url,
      }));
    })) as { host_id: string; transport: string; edge_url?: string }[];
    expect(stored).toEqual([
      {
        host_id: stack.hostId,
        transport: "edge",
        edge_url: stack.edgeUrl,
      },
    ]);

    await page.goto(`${stack.spaUrl}/`);
    const botButton = page.getByRole("button", { name: botName });
    await expect(botButton).toBeVisible({ timeout: 30_000 });
    await botButton.click();
    await expect(page).toHaveURL(
      new RegExp(`/hosts/${stack.hostId}/bots/${botId}$`),
    );
    const message = page.getByRole("textbox", { name: "Message" });
    await message.fill("hello over the edge");
    await page.getByRole("button", { name: "Send" }).click();
    await expect(
      page.getByText("echo: hello over the edge", { exact: true }),
    ).toBeVisible({ timeout: 30_000 });

    const listed = JSON.stringify(
      probe(stack.host, "messages.list", { bot_id: botId }),
    );
    expect(listed).toContain("hello over the edge");
    expect(
      sockets.some((url) =>
        url.startsWith(`ws://127.0.0.1:${stack.edgePort}/v1/peer/`),
      ),
    ).toBe(true);
    const turnStats = stack.turn.stats();
    // Browser relay allocation plus the host's edge/TURN relay allocation.
    expect(turnStats.allocations).toBeGreaterThanOrEqual(2);
    expect(turnStats.relayedPackets).toBeGreaterThan(0);
  });

  test("a changed pinned host key is a hard identity_changed error over the edge", async ({
    page,
  }) => {
    if (stack === undefined) {
      throw new Error("remote stack did not start");
    }
    await pair(page, "op_0080_pair_changed");
    // Simulate a profile pinned to the wrong host key (as after a host key reset).
    await page.evaluate(async (hostId) => {
      const db = await new Promise<IDBDatabase>((resolve, reject) => {
        const request = indexedDB.open("sevn", 1);
        request.onsuccess = () => resolve(request.result);
        request.onerror = () => reject(request.error);
      });
      await new Promise<void>((resolve, reject) => {
        const transaction = db.transaction("profiles", "readwrite");
        const store = transaction.objectStore("profiles");
        const request = store.get(hostId);
        request.onsuccess = () => {
          const profile = request.result as Record<string, unknown>;
          profile.host_pubkey = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA";
          store.put(profile);
        };
        transaction.oncomplete = () => resolve();
        transaction.onerror = () => reject(transaction.error);
      });
      db.close();
    }, stack.hostId);
    await page.goto(`${stack.spaUrl}/`);
    await expect(
      page.getByText("Host identity changed — re-pair to continue", {
        exact: false,
      }),
    ).toBeVisible({ timeout: 30_000 });
  });
});

test.describe("remote pairing over the self-hosted edge", () => {
  test.setTimeout(120_000);
  let stack: RemoteStack | undefined;
  let botId = "";

  test.beforeAll(async () => {
    const started = await startRemoteStack("remote-selfhost", {
      edge: "selfhost",
    });
    stack = started;
    const bot = probe(started.host, "bots.create", {
      name: "Self-hosted edge bot",
      op_id: "op_0080_selfhost_bot",
    }) as { id?: string };
    botId = bot.id ?? "";
    expect(botId).toBeTruthy();
  });

  test.afterAll(async () => {
    await stack?.stop();
    stack = undefined;
  });

  test("pairs over the self-hosted edge with no direct path, then chats", async ({
    page,
  }) => {
    if (stack === undefined) {
      throw new Error("remote stack did not start");
    }
    const ticket = probe(stack.host, "pairing.start", {
      scope: "member",
      op_id: "op_0080_selfhost_pair",
    }) as { qr_uri?: string };
    expect(ticket.qr_uri).toBeTruthy();
    const link = new URL(ticket.qr_uri ?? "");
    expect(link.searchParams.get("e")).toBe(stack.edgeUrl);
    expect(link.searchParams.get("d")).toBeNull();
    await page.goto(`${stack.spaUrl}/pairing`);
    await page
      .getByLabel("Pairing link (paste or scan)")
      .fill(ticket.qr_uri ?? "");
    await page.getByRole("button", { name: "Pair" }).click();
    await expect(page.getByText(/^Paired with /)).toBeVisible({
      timeout: 20_000,
    });
    await page.goto(`${stack.spaUrl}/`);
    const botButton = page.getByRole("button", {
      name: "Self-hosted edge bot",
    });
    await expect(botButton).toBeVisible({ timeout: 30_000 });
    await botButton.click();
    const message = page.getByRole("textbox", { name: "Message" });
    await message.fill("hello over the self-hosted edge");
    await page.getByRole("button", { name: "Send" }).click();
    await expect(
      page.getByText("echo: hello over the self-hosted edge", {
        exact: true,
      }),
    ).toBeVisible({ timeout: 30_000 });
    const listed = JSON.stringify(
      probe(stack.host, "messages.list", { bot_id: botId }),
    );
    expect(listed).toContain("hello over the self-hosted edge");
  });
});
