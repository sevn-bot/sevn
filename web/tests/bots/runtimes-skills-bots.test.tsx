import { type ComponentType, createElement } from "react";
import { expect, test, vi } from "vitest";
import { type Harness, requestParams, startHarness } from "../chat/host.ts";

const modules = import.meta.glob("../../src/app/**/*.tsx");
const botId = "bot_fixture";

async function load(path: string, name: string) {
  const importer = modules[`../../src/app/${path}.tsx`];
  if (!importer) {
    throw new Error(`Missing component: ${path}`);
  }
  const module = (await importer()) as Record<
    string,
    ComponentType<Record<string, unknown>>
  >;
  const component = module[name];
  if (!component) {
    throw new Error(`Missing component export: ${name}`);
  }
  return component;
}

async function view(
  path: string,
  name: string,
  props: Record<string, unknown>,
  replies: Parameters<typeof startHarness>[0],
  verify: (
    testing: typeof import("@testing-library/react"),
    harness: Harness,
  ) => Promise<void>,
) {
  const component = await load(path, name);
  const testing = await import("@testing-library/react");
  const harness = await startHarness(replies);
  try {
    testing.render(createElement(component, props));
    await verify(testing, harness);
  } finally {
    testing.cleanup();
    harness.stop();
  }
}

test("lists skills, surfaces problems, and persists enablement", async () => {
  await view(
    "bots/SkillsPanel",
    "SkillsPanel",
    { botId },
    {
      "skills.list": {
        skills: [
          { name: "fixture", enabled: false, problem: "locally modified" },
        ],
      },
      "skills.enable": {},
    },
    async ({ screen, fireEvent, waitFor }, harness) => {
      await screen.findByText("fixture");
      expect(screen.getByText("locally modified")).toBeTruthy();
      fireEvent.click(screen.getByRole("checkbox", { name: /fixture/i }));
      await waitFor(() => {
        expect(
          requestParams(harness.requests, "skills.enable").at(-1),
        ).toMatchObject({
          bot_id: botId,
          name: "fixture",
          on: true,
        });
      });
    },
  );
});

test("adds a stdio server with a secret reference and assigns it per bot", async () => {
  await view(
    "bots/McpServers",
    "McpServers",
    { botId },
    {
      "mcp.list": {
        servers: [
          {
            id: "mcp_abc",
            name: "Fixture",
            transport: "stdio",
            allowed: false,
          },
        ],
      },
      "mcp.add": { id: "mcp_new" },
      "mcp.allow": {},
      "mcp.secret_refs": { secrets: [{ name: "mcp/fixture", exists: true }] },
    },
    async ({ screen, fireEvent, waitFor }, harness) => {
      fireEvent.click(
        await screen.findByRole("button", { name: /add server/i }),
      );
      fireEvent.change(screen.getByLabelText(/^name$/i), {
        target: { value: "New MCP" },
      });
      fireEvent.change(screen.getByLabelText(/^command$/i), {
        target: { value: "fixture-mcp" },
      });
      fireEvent.change(screen.getByLabelText(/environment variable/i), {
        target: { value: "FIXTURE" },
      });
      fireEvent.change(screen.getByLabelText(/secret reference/i), {
        target: { value: "secret://mcp/fixture" },
      });
      fireEvent.click(screen.getByRole("button", { name: /^save$/i }));
      fireEvent.click(screen.getByRole("checkbox", { name: /allow fixture/i }));
      await waitFor(() => {
        expect(requestParams(harness.requests, "mcp.add").at(-1)).toMatchObject(
          {
            transport: "stdio",
            command: "fixture-mcp",
            env_refs: { FIXTURE: "secret://mcp/fixture" },
          },
        );
        expect(
          requestParams(harness.requests, "mcp.allow").at(-1),
        ).toMatchObject({
          bot_id: botId,
          server_id: "mcp_abc",
        });
      });
    },
  );
});

test("opens provider sign-in and displays the device code", async () => {
  const open = vi.spyOn(window, "open").mockImplementation(() => null);
  try {
    await view(
      "bots/McpServers",
      "McpServers",
      { botId },
      {
        "mcp.list": {
          servers: [
            {
              id: "mcp_oauth",
              name: "OAuth",
              transport: "http",
              auth: "oauth",
            },
          ],
        },
        "mcp.oauth_start": {
          authorization_url: "https://provider.invalid/sign-in",
          verification_uri: "https://provider.invalid/sign-in",
          user_code: "TEST-CODE",
        },
      },
      async ({ screen, fireEvent }, harness) => {
        fireEvent.click(
          await screen.findByRole("button", { name: /sign in/i }),
        );
        await screen.findByText("TEST-CODE");
        expect(open.mock.calls[0]?.[0]).toBe(
          "https://provider.invalid/sign-in",
        );
        expect(
          requestParams(harness.requests, "mcp.oauth_start").at(-1),
        ).toMatchObject({
          server_id: "mcp_oauth",
        });
      },
    );
  } finally {
    open.mockRestore();
  }
});

test("relays OAuth callback parameters and closes on success", async () => {
  const { rememberOAuthHost } = await import(
    "../../src/app/oauth/OAuthCallback.tsx"
  );
  const { servingHostClient } = await import("../../src/client/hooks.ts");
  await rememberOAuthHost("host_b", "fixture-state");
  const clientFor = vi.fn(() => servingHostClient);
  const close = vi.spyOn(window, "close").mockImplementation(() => {});
  window.history.replaceState(
    {},
    "",
    "/oauth/callback?state=fixture-state&code=fixture-code",
  );
  try {
    await view(
      "oauth/OAuthCallback",
      "OAuthCallback",
      { clientFor },
      { "mcp.oauth_complete": {} },
      async ({ waitFor }, harness) => {
        await waitFor(() => {
          expect(
            requestParams(harness.requests, "mcp.oauth_complete").at(-1),
          ).toMatchObject({
            state: "fixture-state",
            code: "fixture-code",
          });
          expect(clientFor).toHaveBeenCalledWith("host_b");
          expect(location.search).toBe("");
          expect(close).toHaveBeenCalledOnce();
        });
      },
    );
  } finally {
    window.history.replaceState({}, "", "/");
    close.mockRestore();
  }
});

test("persists both backup fields", async () => {
  await view(
    "bots/RuntimePicker",
    "RuntimePicker",
    {
      botId,
      runtime: "pydantic_ai",
      model: "openai:primary",
    },
    {
      "models.list": {
        models: [
          { runtime: "pydantic_ai", id: "openai:primary" },
          { runtime: "claude", id: "claude:sonnet" },
        ],
      },
      "bots.update": {},
    },
    async ({ screen, fireEvent, waitFor }, harness) => {
      fireEvent.change(await screen.findByLabelText(/backup runtime/i), {
        target: { value: "claude" },
      });
      fireEvent.change(screen.getByLabelText(/backup model/i), {
        target: { value: "claude:sonnet" },
      });
      fireEvent.click(screen.getByRole("button", { name: /save/i }));
      await waitFor(() => {
        expect(
          requestParams(harness.requests, "bots.update").at(-1),
        ).toMatchObject({
          bot_id: botId,
          backup_runtime: "claude",
          backup_model: "claude:sonnet",
        });
      });
    },
  );
});

test("shows failover and creation provenance", async () => {
  await view(
    "chat/FailoverChip",
    "FailoverChip",
    { runtime: "claude", reason: "quota" },
    {},
    async ({ screen }) => {
      await screen.findByText(/switched to claude: quota/i);
    },
  );
  await view(
    "bots/Provenance",
    "Provenance",
    { createdBy: "Creator" },
    {},
    async ({ screen }) => {
      await screen.findByText(/created by creator/i);
    },
  );
});

test("lets the reader expand and collapse the sub-agent result", async () => {
  await view(
    "chat/SubAgentStep",
    "SubAgentStep",
    { task: "Research", result: "Fixture result" },
    {},
    async ({ screen, fireEvent }) => {
      const button = await screen.findByRole("button", { name: /research/i });
      expect(screen.queryByText("Fixture result")).toBeNull();
      fireEvent.click(button);
      await screen.findByText("Fixture result");
      fireEvent.click(button);
      expect(screen.queryByText("Fixture result")).toBeNull();
    },
  );
});
