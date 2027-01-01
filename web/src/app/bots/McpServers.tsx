import { QueryClientProvider } from "@tanstack/react-query";
import { type FormEvent, useState } from "react";
import type { McpServer, MethodParams } from "../../client/connection.ts";
import {
  createQueryClient,
  useCall,
  useHostClient,
} from "../../client/hooks.ts";
import { hasServingHost } from "../../client/platform.ts";
import {
  oauthCallbackPath,
  rememberOAuthHost,
} from "../oauth/OAuthCallback.tsx";

type Props = { botId: string; hostId?: string | null };

/** The client callback the host accepts from an app, whose pages have no https address. */
const APP_CALLBACK = "sevn://oauth/callback";

export function McpServers(props: Props) {
  const [query] = useState(createQueryClient);
  return (
    <QueryClientProvider client={query}>
      <McpSettings {...props} />
    </QueryClientProvider>
  );
}

function McpSettings({ botId, hostId }: Props) {
  const host = useHostClient();
  const listing = useCall("mcp.list", { bot_id: botId });
  const secrets = useCall("mcp.secret_refs", {});
  const [adding, setAdding] = useState(false);
  const [error, setError] = useState("");
  const [signInUrl, setSignInUrl] = useState("");
  const [device, setDevice] = useState<{
    code: string;
    uri?: string | null;
  } | null>(null);

  async function perform(action: () => Promise<unknown>) {
    setError("");
    try {
      await action();
      await listing.refetch();
    } catch (issue) {
      setError(
        issue instanceof Error ? issue.message : "Unable to update MCP server",
      );
    }
  }

  async function signIn(
    server: McpServer,
    grant: "authorization_code" | "device_code",
  ) {
    setDevice(null);
    setSignInUrl("");
    await perform(async () => {
      const result = await host.call("mcp.oauth_start", {
        server_id: server.id,
        grant,
        redirect_uri: hasServingHost()
          ? new URL(oauthCallbackPath, location.origin).href
          : APP_CALLBACK,
      });
      if (result.state) await rememberOAuthHost(hostId ?? "", result.state);
      if (result.user_code)
        setDevice({ code: result.user_code, uri: result.verification_uri });
      const url = result.authorization_url || result.verification_uri;
      if (url && /^https:\/\//.test(url)) {
        setSignInUrl(url);
        window.open(url, "_blank", "noopener,noreferrer");
      }
    });
  }

  return (
    <section aria-label="MCP servers" className="space-y-2">
      <h2 className="font-medium">MCP servers</h2>
      {(listing.data?.servers ?? []).map((server) => (
        <div className="space-y-1" key={server.id}>
          <label className="flex gap-2">
            <input
              type="checkbox"
              checked={!!server.allowed}
              onChange={(event) => {
                const allowed = event.target.checked;
                void perform(() =>
                  host.call(allowed ? "mcp.allow" : "mcp.deny", {
                    bot_id: botId,
                    server_id: server.id,
                  }),
                );
              }}
            />
            Allow {server.name}
          </label>
          {server.auth === "oauth" ? (
            <div className="flex gap-3">
              {/* No provider can redirect back into the Linux app: device code only. */}
              {hasServingHost() ? (
                <button
                  type="button"
                  onClick={() => void signIn(server, "authorization_code")}
                >
                  {server.signed_in ? "Sign in again" : "Sign in"}
                </button>
              ) : null}
              <button
                type="button"
                onClick={() => void signIn(server, "device_code")}
              >
                Use device code
              </button>
            </div>
          ) : null}
        </div>
      ))}
      {signInUrl && !device ? (
        <a href={signInUrl} target="_blank" rel="noreferrer">
          Open provider
        </a>
      ) : null}
      {device ? (
        <p>
          Device code <strong>{device.code}</strong>
          {device.uri && /^https:\/\//.test(device.uri) ? (
            <>
              {" "}
              ·{" "}
              <a href={device.uri} target="_blank" rel="noreferrer">
                {hasServingHost() ? "Open provider" : device.uri}
              </a>
            </>
          ) : null}
        </p>
      ) : null}
      {adding ? (
        <ServerForm
          secrets={secrets.data?.secrets ?? []}
          secretsError={secrets.error?.message}
          onSave={(configuration) =>
            perform(async () => {
              await host.call("mcp.add", configuration);
              setAdding(false);
            })
          }
          onCancel={() => setAdding(false)}
        />
      ) : secrets.isPending ? (
        <p role="status">Loading secret references…</p>
      ) : (
        <button type="button" onClick={() => setAdding(true)}>
          Add server
        </button>
      )}
      {error || listing.error ? (
        <p role="alert">{error || listing.error?.message}</p>
      ) : null}
    </section>
  );
}

function ServerForm({
  secrets,
  secretsError,
  onSave,
  onCancel,
}: {
  secrets: { name: string; exists: boolean }[];
  secretsError: string | undefined;
  onSave: (configuration: MethodParams["mcp.add"]) => Promise<void>;
  onCancel: () => void;
}) {
  const [transport, setTransport] = useState<"stdio" | "http">("stdio");
  const [auth, setAuth] = useState<"none" | "oauth">("none");

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    const get = (name: string) => String(form.get(name) ?? "").trim();
    const key = get("key");
    const reference = get("reference");
    const refs = key && reference ? { [key]: reference } : {};
    const name = get("name");
    const config: MethodParams["mcp.add"] =
      transport === "stdio"
        ? {
            name,
            transport,
            command: get("command"),
            args: get("args").split("\n").filter(Boolean),
            env_refs: refs,
            auth: key && reference ? "secret_refs" : "none",
          }
        : {
            name,
            transport,
            url: get("url"),
            header_refs: refs,
            auth: key && reference ? "secret_refs" : auth,
          };
    void onSave(config);
  }

  return (
    <form
      onSubmit={submit}
      className="space-y-2 rounded border border-zinc-800 p-2"
    >
      <label className="block">
        Name <input name="name" required />
      </label>
      <label className="block">
        Transport{" "}
        <select
          value={transport}
          onChange={(event) =>
            setTransport(event.target.value === "http" ? "http" : "stdio")
          }
        >
          <option value="stdio">Local command</option>
          <option value="http">HTTP</option>
        </select>
      </label>
      {transport === "stdio" ? (
        <>
          <label className="block">
            Command <input name="command" required />
          </label>
          <label className="block">
            Arguments (one per line) <textarea name="args" />
          </label>
        </>
      ) : (
        <>
          <label className="block">
            Server URL <input name="url" type="url" required />
          </label>
          <label className="block">
            Authentication{" "}
            <select
              value={auth}
              onChange={(event) =>
                setAuth(event.target.value === "oauth" ? "oauth" : "none")
              }
            >
              <option value="none">None or secret reference</option>
              <option value="oauth">OAuth</option>
            </select>
          </label>
        </>
      )}
      {transport === "stdio" || auth !== "oauth" ? (
        <>
          <label className="block">
            {transport === "stdio" ? "Environment variable" : "Header"}{" "}
            <input name="key" />
          </label>
          <label className="block">
            Secret reference{" "}
            <select name="reference">
              <option value="">None</option>
              {secrets
                .filter((secret) => secret.exists)
                .map((secret) => (
                  <option key={secret.name} value={`secret://${secret.name}`}>
                    {secret.name}
                  </option>
                ))}
            </select>
          </label>
          {secretsError ? <p role="alert">{secretsError}</p> : null}
        </>
      ) : null}
      <div className="flex gap-3">
        <button type="submit">Save</button>
        <button type="button" onClick={onCancel}>
          Cancel
        </button>
      </div>
    </form>
  );
}
