import { execFileSync } from "node:child_process";
import { readFileSync } from "node:fs";
import path from "node:path";
import { expect, test } from "@playwright/test";
import { statePath } from "./global-setup.ts";

const seed = `
import asyncio
from sevn.domain.agents import AgentService
from sevn.domain.bots import BotService
from sevn.genui.mcp_apps import store_ui_resource

async def read(_uri):
    return '<!doctype html><title>Fixture sandbox</title>'

async def main():
    bot = await BotService().create('MCP sandbox fixture')
    agent = await AgentService().spawn(bot.id)
    attachment = await store_ui_resource(uri='ui://fixture/panel', agent_id=agent.id, read_resource=read)
    print(attachment.id)

asyncio.run(main())
`;

test("isolated MCP App cannot read serving-host cookies", async ({ page }) => {
  const state = JSON.parse(readFileSync(statePath, "utf8")) as {
    home: string;
    baseURL: string;
    token: string;
  };
  const id = execFileSync("uv", ["run", "python", "-c", seed], {
    cwd: path.resolve(import.meta.dirname, "../.."),
    encoding: "utf8",
    env: {
      ...process.env,
      SEVN_HOME: state.home,
      SEVN_WORKSPACES: path.join(state.home, "workspaces"),
      SEVN_SECRETS__BACKEND: "age-file",
    },
  }).trim();
  await page.goto(
    `${state.baseURL}/auth/login?token=${encodeURIComponent(state.token)}`,
  );
  await page.evaluate((attachmentId) => {
    const frame = document.createElement("iframe");
    frame.setAttribute("sandbox", "allow-scripts allow-forms");
    frame.id = "sandbox-fixture";
    frame.src = `/apps/${attachmentId}`;
    document.body.append(frame);
  }, id);
  const iframe = page.locator("#sandbox-fixture");
  const content = await iframe.elementHandle();
  const frame = await content?.contentFrame();
  if (!frame) throw new Error("MCP App frame was not created");
  await frame.waitForURL(`**/apps/${id}`);
  await expect.poll(() => frame.title()).toBe("Fixture sandbox");
  const result = await frame.evaluate(() => {
    try {
      void document.cookie;
      return "accessible";
    } catch (error) {
      return error instanceof DOMException ? error.name : "unexpected";
    }
  });
  expect(result).toBe("SecurityError");
});
