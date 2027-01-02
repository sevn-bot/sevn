import { execFileSync } from "node:child_process";
import path from "node:path";
import { expect, test } from "@playwright/test";
import {
  RESOLVER_ARGS,
  shortCode,
  startTwoHosts,
  stopHost,
  TEST_HOSTNAME,
} from "./support/twohosts.ts";

const html = `<!doctype html><h1>Paired attachment content</h1><p id="status"></p><button id="refresh">Refresh panel</button>
<script>
  try { parent.document.title; } catch { status = "opaque"; }
  document.getElementById("status").textContent = status;
  document.getElementById("refresh").onclick = () => {
    parent.postMessage({jsonrpc:"2.0", method:"ui/tool-call", params:{name:"refresh", arguments:{count:2}}}, "*");
  };
  addEventListener("securitypolicyviolation", (event) => {
    if (event.effectiveDirective === "connect-src") {
      document.getElementById("status").textContent += " and network blocked";
    }
  });
  fetch("/paired-attachment-csp-probe").catch(() => {});
  parent.postMessage({jsonrpc:"2.0", method:"ui/size", params:{height:333}}, "*");
</script>`;

test.use({ launchOptions: { args: RESOLVER_ARGS } });

test("renders a paired host attachment with the app sandbox and CSP", async ({
  page,
}) => {
  test.setTimeout(60_000);
  const { a, b } = await startTwoHosts("apps");
  try {
    const root = path.resolve(import.meta.dirname, "../..");
    execFileSync(
      "uv",
      ["run", "python", "web/e2e/support/seed_mcp_app.py", b.home, html],
      {
        cwd: root,
      },
    );
    const appRequests: string[] = [];
    const socketMethods: { url: string; method: string }[] = [];
    const actionIds = new Set<string>();
    const actionResults: unknown[] = [];
    page.on("request", (request) => {
      const url = new URL(request.url());
      if (url.pathname.startsWith("/apps/")) appRequests.push(url.pathname);
    });
    page.on("websocket", (socket) => {
      socket.on("framesent", ({ payload }) => {
        if (typeof payload !== "string") return;
        const frame = JSON.parse(payload);
        if (frame.t !== "req" || !["apps.read", "ui.action"].includes(frame.m))
          return;
        socketMethods.push({ url: socket.url(), method: frame.m });
        if (frame.m === "ui.action") actionIds.add(frame.id);
      });
      socket.on("framereceived", ({ payload }) => {
        if (typeof payload !== "string") return;
        const frame = JSON.parse(payload);
        if (frame.t === "res" && actionIds.has(frame.id))
          actionResults.push(frame.r ?? frame.e);
      });
    });
    const code = shortCode(b);
    await page.goto(
      `${a.base}/auth/login?token=${encodeURIComponent(a.token)}`,
    );
    await page.goto(`${a.base}/pairing`);
    const remote = `ws://${TEST_HOSTNAME}:${b.port}/ws`;
    await page.getByLabel("Host address").fill(remote);
    await page.getByLabel("Short code").fill(code);
    await page.getByRole("button", { name: "Pair" }).click();
    await page.getByLabel("Allow plain ws:// for this host").check();
    await page.getByRole("button", { name: "Pair" }).click();
    await expect(page.getByText(/^Paired with /)).toBeVisible();
    await page.goto(`${a.base}/`);
    await page.getByRole("button", { name: "Remote app bot" }).click();
    const frame = page.frameLocator('iframe[title="MCP app"]');
    await expect(
      frame.getByRole("heading", { name: "Paired attachment content" }),
    ).toBeVisible({ timeout: 5000 });
    await expect(frame.locator("#status")).toHaveText(
      "opaque and network blocked",
    );
    await expect(frame.owner()).toHaveAttribute("height", "333");
    await frame.getByRole("button", { name: "Refresh panel" }).click();
    await expect
      .poll(() => actionResults)
      .toEqual([
        expect.objectContaining({ job_id: expect.stringMatching(/^job_/) }),
      ]);
    expect(appRequests).toEqual(["/apps/frame"]);
    expect(socketMethods).toEqual([
      { url: remote, method: "apps.read" },
      { url: remote, method: "ui.action" },
    ]);
  } finally {
    await Promise.all([stopHost(a), stopHost(b)]);
  }
});
