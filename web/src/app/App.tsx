import { QueryClientProvider } from "@tanstack/react-query";
import { useCallback, useEffect, useRef, useState } from "react";
import type { DeviceScope, HostProfile } from "../client/connection.ts";
import { createQueryClient } from "../client/hooks.ts";
import {
  type Connection,
  cancelConnect,
  connect,
  type DeviceAuth,
  type Status,
} from "../client/index.ts";
import { pairDevice } from "../client/pairing.ts";
import { hasServingHost, platform } from "../client/platform.ts";
import { BotList } from "./bots/BotList.tsx";
import { ControlBanner } from "./ControlBanner.tsx";
import { Chat } from "./chat/Chat.tsx";
import { AuditLog } from "./control/AuditLog.tsx";
import { HostControl } from "./control/HostControl.tsx";
import { InUse } from "./device/InUse.tsx";
import { DevicesPage } from "./devices/DevicesPage.tsx";
import { BriefPage } from "./fleet/BriefPage.tsx";
import { Dashboard } from "./fleet/Dashboard.tsx";
import { SharePage } from "./fleet/SharePage.tsx";
import { Approvals } from "./hosts/Approvals.tsx";
import { type HostClient, HostClientProvider } from "./hosts/HostClient.tsx";
import { Inbox } from "./hosts/Inbox.tsx";
import {
  type HostView,
  problemText,
  profileStore,
  sameOrigin,
  useMultiHost,
} from "./hosts/useHosts.ts";
import { showHostNotification } from "./notify.ts";
import {
  OAuthCallback,
  oauthCallbackPath,
  oauthHost,
} from "./oauth/OAuthCallback.tsx";
import {
  type PairedHost,
  type PairInput,
  PairingPage,
} from "./pairing/PairingPage.tsx";
import {
  agentPath,
  botPath,
  devicesPath,
  fleetPath,
  go,
  hostBotPath,
  hostControlPath,
  isBriefPath,
  newBotPath,
  pairingPath,
  routeFromPath,
  secretsPath,
  shareFromPath,
  thisDevicePath,
} from "./routes.ts";
import { SecretsSettings } from "./secrets/SecretsSettings.tsx";
import { DeviceCaps } from "./settings/DeviceCaps.tsx";
import { RightPanel } from "./shell/RightPanel.tsx";
import { Shell } from "./shell/Shell.tsx";
import { Sidebar } from "./shell/Sidebar.tsx";

type ShownEvent = {
  seq: number;
  kind: string;
};

function socketUrl(): string {
  const protocol = window.location.protocol === "https:" ? "wss:" : "ws:";
  return `${protocol}//${window.location.host}/ws`;
}

/**
 * The device key this browser holds for the host that serves the page, if it paired with
 * it (plan 0055 D6). A same-origin page reached through a proxy or a container's published
 * port is not loopback (D4), so it answers the host's challenge with this key.
 */
async function ownDevice(): Promise<DeviceAuth | undefined> {
  try {
    const own = socketUrl();
    const profile = (await profileStore().list()).find(
      (item) =>
        item.direct_url !== undefined && sameOrigin(item.direct_url, own),
    );
    if (profile === undefined) {
      return undefined;
    }
    return {
      id: profile.device_id,
      key: profile.device_key,
      hostPubkey: profile.host_pubkey,
      hostFp: profile.host_pubkey_fp,
    };
  } catch {
    return undefined;
  }
}

function remember(
  events: ShownEvent[],
  seq: number,
  kind: string,
): ShownEvent[] {
  if (events.some((event) => event.seq === seq)) {
    return events;
  }
  return [...events, { seq, kind }];
}

export default function App() {
  // A share link is for someone who is not the owner: no login and no socket.
  const share = shareFromPath(window.location.pathname);
  if (share !== null) {
    return <SharePage shareId={share.shareId} secret={share.secret} />;
  }
  return <OwnerApp />;
}

function OwnerApp() {
  const [status, setStatus] = useState<Status>("connecting");
  const [transport, setTransport] = useState<"ws" | "webrtc">("ws");
  const ownProblem = problemText(status, null);
  const [scope, setScope] = useState<DeviceScope>("read_only");
  const [hostId, setHostId] = useState("");
  const [control, setControl] = useState<HostProfile>();
  const [settingsClient] = useState(createQueryClient);
  const [forgetError, setForgetError] = useState<string | null>(null);
  const [events, setEvents] = useState<ShownEvent[]>([]);
  const [location, setLocation] = useState(() => window.location.pathname);
  const connectionRef = useRef<Connection | null>(null);
  // The Linux app has no serving host (plan 0072): the pages that talk to one fall back home.
  const served = hasServingHost();
  const path =
    served ||
    location === devicesPath ||
    location === thisDevicePath ||
    location === pairingPath ||
    routeFromPath(location).hostId !== null
      ? location
      : "/";
  const route = routeFromPath(path);
  const [profilesVersion, setProfilesVersion] = useState(0);
  const reloadProfiles = useCallback(() => {
    setProfilesVersion((current) => current + 1);
  }, []);
  // Bumped when this browser pairs with the host that serves the page (D6): the page's own
  // connection then reconnects with that device key.
  const [ownVersion, setOwnVersion] = useState(0);
  const multiHost = useMultiHost(
    served ? { hostId, status, url: socketUrl() } : null,
    profilesVersion,
    reloadProfiles,
  );
  const multi = multiHost.remotes.length > 0;

  async function pairHost(input: PairInput): Promise<PairedHost> {
    const profile = await pairDevice({
      url: input.url,
      ticket: input.code,
      ...(platform().kind === "tauri"
        ? { deviceName: "Linux app", platform: "linux" }
        : {
            deviceName: `Browser at ${window.location.host}`,
            platform: "web",
          }),
      store: profileStore(),
      allowPlainWs: input.allowPlainWs,
      ...(input.privateNetworks === undefined
        ? {}
        : { privateNetworks: input.privateNetworks }),
      ...(input.expectedFp === undefined
        ? {}
        : { expectedFp: input.expectedFp }),
      ...(input.expectedHostId === undefined
        ? {}
        : { expectedHostId: input.expectedHostId }),
      ...(input.edgeUrl === undefined ? {} : { edgeUrl: input.edgeUrl }),
      confirmReplace: (existing) =>
        typeof globalThis.confirm === "function"
          ? globalThis.confirm(
              `Replace the existing pairing for ${existing.name}?`,
            )
          : false,
    });
    reloadProfiles();
    if (
      served &&
      profile.direct_url !== undefined &&
      sameOrigin(profile.direct_url, socketUrl())
    ) {
      connectionRef.current = null;
      setScope("read_only");
      setOwnVersion((current) => current + 1);
    }
    return { host_id: profile.host_id, name: profile.name };
  }

  useEffect(() => {
    const sync = () => {
      setLocation(window.location.pathname);
    };
    window.addEventListener("popstate", sync);
    return () => {
      window.removeEventListener("popstate", sync);
    };
  }, []);

  // biome-ignore lint/correctness/useExhaustiveDependencies: ownVersion is the reconnect signal.
  useEffect(() => {
    if (!hasServingHost()) {
      return;
    }
    let alive = true;
    let current: Connection | undefined;
    let connectionStatus: Status = "connecting";
    let generation = 0;
    setScope("read_only");
    setTransport("ws");

    const isCurrent = (session: number) =>
      alive &&
      connectionStatus === "connected" &&
      generation === session &&
      current !== undefined &&
      connectionRef.current === current;

    function refreshControl(connection: Connection, session: number) {
      void connection.call("control.get", {}).then(
        (result) => {
          if (isCurrent(session)) setControl(result.profile);
        },
        () => undefined,
      );
    }

    function refreshSession(connection: Connection) {
      const session = generation;
      if (!isCurrent(session)) return;
      refreshControl(connection, session);
      void connection.call("system.info", {}).then(
        (info) => {
          if (!isCurrent(session)) return;
          setHostId(info.host_id);
          const granted = "session_scope" in info ? info.session_scope : null;
          setScope(
            granted === "owner" || granted === "member" ? granted : "read_only",
          );
        },
        () => undefined,
      );
    }

    void ownDevice()
      .then((device) => {
        if (!alive) {
          return new Promise<Connection>(() => undefined);
        }
        return connect({
          url: socketUrl(),
          lastSeq: 0,
          ...(device === undefined ? {} : { device }),
          onStatus: (next) => {
            if (!alive || next === connectionStatus) return;
            connectionStatus = next;
            generation += 1;
            setStatus(next);
            setScope("read_only");
            if (next === "connected" && current !== undefined) {
              refreshSession(current);
            }
          },
        });
      })
      .then(
        (connection) => {
          if (!alive) {
            connection.close();
            return;
          }
          current = connection;
          connectionRef.current = connection;
          refreshSession(connection);
          connection.onEvent((event) => {
            if (!alive) {
              return;
            }
            if (event.k === "transport.webrtc") {
              setTransport("webrtc");
              return;
            }
            if (event.k === "transport.fallback") {
              setTransport("ws");
              return;
            }
            if (event.k === "notify") showHostNotification(event.d);
            setEvents((existing) => remember(existing, event.s, event.k));
            if (event.k === "audit" && event.d.action === "control.set") {
              refreshControl(connection, generation);
            }
          });
        },
        () => {
          if (alive) {
            // A refusal already set its status: the connection stopped and will not redial.
            setStatus((current) =>
              problemText(current, null) === undefined
                ? "reconnecting"
                : current,
            );
          }
        },
      );
    return () => {
      alive = false;
      current?.close();
      cancelConnect();
      connectionRef.current = null;
    };
  }, [ownVersion]);

  async function onPing(): Promise<void> {
    const current = connectionRef.current;
    if (current === null) {
      return;
    }
    try {
      const result = await current.call("system.ping", { note: "hi" });
      setEvents((existing) => remember(existing, result.seq, "system.ping"));
    } catch {
      // The event row is also appended when the evt frame is delivered.
    }
  }

  if (path === oauthCallbackPath) {
    const callbackHost = oauthHost();
    if (callbackHost !== null && callbackHost !== hostId) {
      const client = multiHost.client(callbackHost);
      return client === null ? (
        <p role="status">Connecting to the MCP host…</p>
      ) : (
        <HostClientProvider client={client}>
          <OAuthCallback />
        </HostClientProvider>
      );
    }
    return status === "connected" ? (
      <OAuthCallback />
    ) : (
      <p role="status">Connecting to the MCP host…</p>
    );
  }

  const page = isBriefPath(path) ? (
    <BriefPage />
  ) : path === devicesPath ? (
    <DevicesPage />
  ) : path === thisDevicePath ? (
    <DeviceCaps />
  ) : path === secretsPath ? (
    <SecretsSettings />
  ) : path === hostControlPath ? (
    <QueryClientProvider client={settingsClient}>
      <div className="space-y-6">
        <HostControl />
        <AuditLog />
      </div>
    </QueryClientProvider>
  ) : path === pairingPath ? (
    <PairingPage pair={pairHost} />
  ) : path === newBotPath ? (
    <BotList createOpen canCreate={scope !== "read_only"} />
  ) : path === fleetPath ? (
    <Dashboard />
  ) : route.botId !== null &&
    route.hostId !== null &&
    route.hostId !== hostId ? (
    <RemoteChat
      hostId={route.hostId}
      botId={route.botId}
      agentId={route.agentId}
      client={multiHost.client(route.hostId)}
      name={
        multiHost.views.find((view) => view.host_id === route.hostId)?.name ??
        null
      }
    />
  ) : route.botId !== null ? (
    <Chat key={route.botId} botId={route.botId} agentId={route.agentId} />
  ) : multi ? (
    <MultiHostHome
      views={multiHost.views}
      served={served}
      canCreate={scope !== "read_only"}
    />
  ) : !served ? (
    <NoHosts
      loaded={multiHost.loaded}
      error={multiHost.loadError}
      onRetry={reloadProfiles}
    />
  ) : (
    <>
      <Dashboard />
      <BotList canCreate={scope !== "read_only"} />
    </>
  );

  return (
    <div className="min-h-screen bg-zinc-950 text-zinc-100">
      <header className="flex flex-wrap items-baseline gap-3 border-b border-zinc-800 px-4 py-3">
        {served ? <p>{status}</p> : null}
        {served ? (
          <p
            data-testid="transport"
            className="font-mono text-xs text-zinc-500"
          >
            {transport}
          </p>
        ) : null}
        {ownProblem !== undefined ? (
          <p role="alert" className="text-sm text-red-300">
            {ownProblem}
          </p>
        ) : null}
        {hostId !== "" ? <p className="font-mono text-sm">{hostId}</p> : null}
        <nav aria-label="Settings" className="ml-auto flex gap-3 text-sm">
          {served ? (
            <>
              <button
                type="button"
                className="text-zinc-400 underline"
                onClick={() => go(secretsPath)}
              >
                Secrets
              </button>
              <button
                type="button"
                className="text-zinc-400 underline"
                onClick={() => go(hostControlPath)}
              >
                Host control
              </button>
            </>
          ) : null}
          <button
            type="button"
            className="text-zinc-400 underline"
            onClick={() => {
              go(devicesPath);
            }}
          >
            Devices
          </button>
          <button
            type="button"
            className="text-zinc-400 underline"
            onClick={() => {
              go(thisDevicePath);
            }}
          >
            This device
          </button>
          <button
            type="button"
            className="text-zinc-400 underline"
            onClick={() => {
              go(pairingPath);
            }}
          >
            Add a host
          </button>
        </nav>
      </header>
      <InUse />
      {isBriefPath(path) ? (
        page
      ) : (
        <Shell
          key={path}
          path={path}
          sidebar={
            <Sidebar
              scope={scope}
              channels={[]}
              hosts={multiHost.views.map((view) => ({
                host_id: view.host_id,
                name: view.name,
                reachable: view.reachable,
                bots: view.bots,
                removable: !view.local,
                ...(view.problem === undefined
                  ? {}
                  : { problem: view.problem }),
              }))}
              onPick={(pickedHost, botId) => {
                const local = multiHost.views.find(
                  (view) => view.host_id === pickedHost,
                )?.local;
                go(botPath(local === false ? pickedHost : null, botId));
              }}
              onForget={(hostId) => {
                setForgetError(null);
                void multiHost
                  .forget(hostId)
                  .then((warning) => {
                    setForgetError(warning ?? null);
                  })
                  .catch((error: unknown) => {
                    setForgetError(
                      error instanceof Error
                        ? error.message
                        : "Could not forget host",
                    );
                  });
              }}
            />
          }
          panel={
            route.botId === null ? (
              <p className="text-sm text-zinc-400">
                Select a bot to see its details.
              </p>
            ) : route.hostId !== null && route.hostId !== hostId ? (
              <RemoteInspector
                hostId={route.hostId}
                botId={route.botId}
                agentId={route.agentId}
                client={multiHost.client(route.hostId)}
              />
            ) : (
              <RightPanel botId={route.botId} agentId={route.agentId} />
            )
          }
        >
          {served ? (
            <button
              type="button"
              className="rounded bg-zinc-100 px-3 py-1.5 text-sm font-medium text-zinc-950 disabled:opacity-40"
              disabled={status !== "connected"}
              onClick={() => {
                void onPing();
              }}
            >
              Ping
            </button>
          ) : null}
          {forgetError !== null ? (
            <p role="alert" className="text-red-300">
              {forgetError}
            </p>
          ) : null}
          {control ? (
            <ControlBanner
              level={control.level}
              dockerSocket={control.docker_socket}
            />
          ) : null}
          {page}
          <ul className="space-y-1 font-mono text-sm">
            {events.map((event) => (
              <li key={event.seq}>{`event #${event.seq} — ${event.kind}`}</li>
            ))}
          </ul>
        </Shell>
      )}
    </div>
  );
}

function RemoteInspector({
  hostId,
  botId,
  agentId,
  client,
}: {
  hostId: string;
  botId: string;
  agentId: string | null;
  client: HostClient | null;
}) {
  if (client === null) return <p>Connecting to host…</p>;
  return (
    <HostClientProvider client={client}>
      <RightPanel
        key={`${hostId}|${botId}`}
        hostId={hostId}
        botId={botId}
        agentId={agentId}
      />
    </HostClientProvider>
  );
}

/** A bot's chat on a paired host: Chat talks to that host's connection only. */
function RemoteChat({
  hostId,
  botId,
  agentId,
  client,
  name,
}: {
  hostId: string;
  botId: string;
  agentId: string | null;
  client: HostClient | null;
  name: string | null;
}) {
  if (client === null) {
    return (
      <p className="text-sm text-zinc-400">
        {name === null ? "Connecting…" : `Connecting to ${name}…`}
      </p>
    );
  }
  return (
    <HostClientProvider client={client}>
      <Chat
        key={`${hostId}|${botId}`}
        hostId={hostId}
        botId={botId}
        agentId={agentId}
      />
    </HostClientProvider>
  );
}

/** Home in the Linux app before any host is paired, or while its profiles cannot be read. */
function NoHosts({
  loaded,
  error,
  onRetry,
}: {
  loaded: boolean;
  error: string | null;
  onRetry: () => void;
}) {
  if (error !== null) {
    return (
      <div className="space-y-2">
        <p role="alert" className="text-red-300">
          {error}
        </p>
        <button type="button" className="underline" onClick={onRetry}>
          Try again
        </button>
      </div>
    );
  }
  if (!loaded) {
    return null;
  }
  return (
    <section className="space-y-3">
      <h1 className="text-lg font-medium">No hosts yet</h1>
      <p className="text-sm text-zinc-400">
        Pair this app with a sevn host to see its bots and what waits on you.
      </p>
      <button
        type="button"
        className="rounded bg-zinc-100 px-3 py-1.5 text-sm font-medium text-zinc-950"
        onClick={() => {
          go(pairingPath);
        }}
      >
        Pair your first host
      </button>
    </section>
  );
}

/** Home with paired hosts (plan 0055 D9): one Inbox and one Approvals across hosts. */
function MultiHostHome({
  views,
  served,
  canCreate,
}: {
  views: HostView[];
  served: boolean;
  canCreate: boolean;
}) {
  const hosts = views.map((view) => ({
    host_id: view.host_id,
    name: view.name,
    available: view.available,
    waiting: view.waiting,
  }));
  const open = (hostId: string, item: { bot_id: string; agent_id: string }) => {
    const local = views.find((view) => view.host_id === hostId)?.local;
    go(
      local === false
        ? `${hostBotPath(hostId, item.bot_id)}/agents/${encodeURIComponent(item.agent_id)}`
        : agentPath(item.bot_id, item.agent_id),
    );
  };
  return (
    <>
      <div className="grid gap-4 lg:grid-cols-2">
        <Inbox hosts={hosts} onOpen={open} />
        <Approvals hosts={hosts} onOpen={open} />
      </div>
      {served ? (
        <>
          <button
            type="button"
            className="text-sm text-zinc-400 underline"
            onClick={() => {
              go(fleetPath);
            }}
          >
            This host's dashboard
          </button>
          <BotList canCreate={canCreate} />
        </>
      ) : null}
    </>
  );
}
