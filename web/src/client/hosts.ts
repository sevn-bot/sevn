/**
 * Many hosts at once (plan 0055 D6): one direct connection per profile while the tab is
 * visible. Each host keeps its own `seq` cursor; events reach handlers tagged with their
 * host id, in that host's order, and sequences are never merged across hosts. A host that is
 * down, refused by the D7 check, or failing its handshake does not affect the others.
 */
import {
  type ClientStatus,
  type Connection,
  type HostClient,
  type MethodName,
  type MethodParams,
  type MethodResult,
  openConnection,
  type ProtocolEvent,
  type ScreencastHandler,
  type ScreenVideoHandler,
} from "./connection.ts";
import { DirectUrlRefused } from "./errors.ts";
import { platform } from "./platform.ts";
import { checkDirectUrl, type HostProfile } from "./profiles.ts";

/** A connection status, `idle` before `start`/after `stop`, `refused` by the D7 check. */
export type HostStatus = ClientStatus;

export type HostEventHandler = (hostId: string, event: ProtocolEvent) => void;

export type HostStatusHandler = (hostId: string, status: HostStatus) => void;

export type Hosts = {
  /** Dial every profile that passes the D7 check. */
  start: () => void;
  /** Close every connection; each host keeps its cursor for the next `start`. */
  stop: () => void;
  onEvent: (handler: HostEventHandler) => () => void;
  /** Called on every status change of any host. */
  onStatus: (handler: HostStatusHandler) => () => void;
  status: (hostId: string) => HostStatus;
  /** Why a host is not connected (`DirectUrlRefused`, `HostIdentityChanged`, …), if known. */
  error: (hostId: string) => Error | null;
  call: <M extends MethodName>(
    hostId: string,
    method: M,
    params: MethodParams[M],
  ) => Promise<MethodResult[M]>;
  /** One host's calls, events and ticks (the same object for the same host). */
  client: (hostId: string) => HostClient;
};

type TickHandler = (data: Record<string, unknown>) => void;

type Entry = {
  profile: HostProfile;
  connection: Connection | null;
  status: HostStatus;
  error: Error | null;
  lastSeq: number;
  /** Tick subscriptions; re-attached to every new connection of this host. */
  ticks: { kind: string; handler: TickHandler }[];
  /** Screencast subscriptions; re-attached when the host reconnects. */
  screencasts: { handler: ScreencastHandler; off: (() => void) | null }[];
  /** Screen-video subscriptions; re-attached when the host reconnects. */
  screenVideos: { handler: ScreenVideoHandler; off: (() => void) | null }[];
};

/** Statuses the client never leaves on its own: the user has to act (re-pair, fix the URL). */
const FINAL: ReadonlySet<HostStatus> = new Set<HostStatus>([
  "refused",
  "unauthorized",
  "incompatible",
  "identity_changed",
  "blocked",
]);

export function createHosts(options: {
  profiles: readonly HostProfile[];
}): Hosts {
  const entries = new Map<string, Entry>();
  for (const profile of options.profiles) {
    entries.set(profile.host_id, {
      profile,
      connection: null,
      status: "idle",
      error: null,
      lastSeq: 0,
      ticks: [],
      screencasts: [],
      screenVideos: [],
    });
  }
  const handlers: HostEventHandler[] = [];
  const statusHandlers: HostStatusHandler[] = [];
  let running = false;

  function setStatus(entry: Entry, next: HostStatus): void {
    if (entry.status === next) {
      return;
    }
    entry.status = next;
    for (const handler of [...statusHandlers]) {
      handler(entry.profile.host_id, next);
    }
  }

  function open(entry: Entry): void {
    if (entry.connection !== null || FINAL.has(entry.status)) {
      return;
    }
    const profile = entry.profile;
    const hostId = profile.host_id;
    const edgeUrl = profile.transport === "edge" ? profile.edge_url : undefined;
    if (
      profile.transport === "edge" &&
      (edgeUrl === undefined || edgeUrl === "")
    ) {
      entry.error = new Error("edge profile has no edge URL");
      setStatus(entry, "refused");
      return;
    }
    const directUrl = profile.direct_url;
    let preferDirect = false;
    if (edgeUrl === undefined) {
      if (directUrl === undefined) {
        entry.error = new Error("profile has no direct URL");
        setStatus(entry, "refused");
        return;
      }
      const directCheck = checkDirectUrl(directUrl, {
        private_networks: profile.private_networks,
        allow_plain_ws: profile.allow_plain_ws,
      });
      // D7 runs before any direct socket exists.
      if (!directCheck.ok) {
        entry.error = new DirectUrlRefused(directUrl, directCheck.reason);
        setStatus(entry, "refused");
        return;
      }
    } else {
      if (
        !edgeUrl.startsWith("https://") &&
        !edgeUrl.startsWith("http://") &&
        !edgeUrl.startsWith("wss://") &&
        !edgeUrl.startsWith("ws://")
      ) {
        entry.error = new Error("edge URL must be an http(s):// URL");
        setStatus(entry, "refused");
        return;
      }
      if (directUrl !== undefined) {
        // Edge profiles keep direct_url too: try it first when D7 allows it, and
        // fall back to the edge when the direct path is unreachable.
        preferDirect = checkDirectUrl(directUrl, {
          private_networks: profile.private_networks,
          allow_plain_ws: profile.allow_plain_ws,
        }).ok;
      }
    }
    entry.error = null;
    const { connection, ready } = openConnection({
      url: directUrl ?? "",
      lastSeq: entry.lastSeq,
      device: {
        id: profile.device_id,
        key: profile.device_key,
        hostPubkey: profile.host_pubkey,
        hostFp: profile.host_pubkey_fp,
      },
      ...(edgeUrl === undefined
        ? {}
        : { edge: { edgeUrl, hostId: profile.host_id }, preferDirect }),
    });
    entry.connection = connection;
    for (const tick of entry.ticks) {
      connection.onTick(tick.kind, tick.handler);
    }
    for (const viewer of entry.screencasts) {
      viewer.off = connection.onScreencast(viewer.handler);
    }
    for (const viewer of entry.screenVideos) {
      viewer.off = connection.onScreenVideo?.(viewer.handler) ?? null;
    }
    connection.onStatus((next) => {
      if (entry.connection === connection) {
        setStatus(entry, next);
      }
    });
    connection.onEvent((event) => {
      if (entry.connection !== connection) {
        return;
      }
      entry.lastSeq = event.s;
      for (const handler of [...handlers]) {
        handler(hostId, event);
      }
    });
    ready.catch((reason: unknown) => {
      if (entry.connection === connection) {
        entry.error =
          reason instanceof Error ? reason : new Error(String(reason));
      }
    });
  }

  function clearScreenVideos(entry: Entry): void {
    for (const viewer of entry.screenVideos) {
      viewer.off?.();
      viewer.off = null;
      viewer.handler(null);
    }
  }

  function suspend(entry: Entry): void {
    const connection = entry.connection;
    if (connection === null || FINAL.has(entry.status)) {
      return;
    }
    entry.connection = null;
    for (const viewer of entry.screencasts) {
      viewer.off?.();
      viewer.off = null;
    }
    clearScreenVideos(entry);
    setStatus(entry, "idle");
    connection.close();
  }

  function onVisibility(): void {
    // The Linux app keeps its hosts while the window is hidden: that is when its
    // notifications and tray count matter (plan 0072 F1).
    if (!running || platform().kind === "tauri") {
      return;
    }
    const hidden = document.visibilityState === "hidden";
    for (const entry of entries.values()) {
      if (hidden) {
        suspend(entry);
      } else {
        open(entry);
      }
    }
  }

  const clients = new Map<string, HostClient>();

  function hostClient(hostId: string): HostClient {
    const known = clients.get(hostId);
    if (known !== undefined) {
      return known;
    }
    const made: HostClient = {
      call: (method, params) => api.call(hostId, method, params),
      transcribe: (botId, audio, agentId) =>
        entries.get(hostId)?.connection?.transcribe(botId, audio, agentId) ??
        Promise.reject(new Error("not connected")),
      speak: (messageId) =>
        entries.get(hostId)?.connection?.speak(messageId) ??
        Promise.reject(new Error("not connected")),
      enableScreenVideo: () =>
        entries.get(hostId)?.connection?.enableScreenVideo?.() ??
        Promise.resolve(),
      onScreencast: (handler) => {
        const entry = entries.get(hostId);
        if (entry === undefined) {
          return () => undefined;
        }
        const viewer = {
          handler,
          off: entry.connection?.onScreencast(handler) ?? null,
        };
        entry.screencasts.push(viewer);
        return () => {
          const index = entry.screencasts.indexOf(viewer);
          if (index >= 0) {
            entry.screencasts.splice(index, 1);
          }
          viewer.off?.();
          viewer.off = null;
        };
      },
      onScreenVideo: (handler) => {
        const entry = entries.get(hostId);
        if (entry === undefined) {
          return () => undefined;
        }
        const viewer = {
          handler,
          off: entry.connection?.onScreenVideo?.(handler) ?? null,
        };
        entry.screenVideos.push(viewer);
        return () => {
          const index = entry.screenVideos.indexOf(viewer);
          if (index >= 0) {
            entry.screenVideos.splice(index, 1);
          }
          viewer.off?.();
          viewer.off = null;
        };
      },
      onStatus: (handler) => {
        const entry = entries.get(hostId);
        if (entry === undefined) {
          handler("idle");
          return () => undefined;
        }
        const off = api.onStatus((id, status) => {
          if (id === hostId) {
            handler(status);
          }
        });
        handler(entry.status);
        return off;
      },

      onEvent: (handler) =>
        api.onEvent((from, event) => {
          if (from === hostId) {
            handler(event);
          }
        }),
      onTick: (kind, handler) => {
        const entry = entries.get(hostId);
        if (entry === undefined) {
          return () => undefined;
        }
        // A wrapper per subscription, so the same handler twice unsubscribes once each.
        const tick = {
          kind,
          handler: (data: Record<string, unknown>) => handler(data),
        };
        entry.ticks.push(tick);
        entry.connection?.onTick(kind, tick.handler);
        return () => {
          const index = entry.ticks.indexOf(tick);
          if (index >= 0) {
            entry.ticks.splice(index, 1);
          }
          entry.connection?.offTick(kind, tick.handler);
        };
      },
    };
    clients.set(hostId, made);
    return made;
  }

  const api: Hosts = {
    client: hostClient,
    start() {
      if (!running && typeof document !== "undefined") {
        document.addEventListener("visibilitychange", onVisibility);
      }
      running = true;
      for (const entry of entries.values()) {
        open(entry);
      }
    },
    stop() {
      if (running && typeof document !== "undefined") {
        document.removeEventListener("visibilitychange", onVisibility);
      }
      running = false;
      for (const entry of entries.values()) {
        const connection = entry.connection;
        entry.connection = null;
        entry.error = null;
        for (const viewer of entry.screencasts) {
          viewer.off?.();
          viewer.off = null;
        }
        clearScreenVideos(entry);
        setStatus(entry, "idle");
        connection?.close();
      }
    },
    onEvent(handler) {
      handlers.push(handler);
      return () => {
        const index = handlers.indexOf(handler);
        if (index >= 0) {
          handlers.splice(index, 1);
        }
      };
    },
    onStatus(handler) {
      statusHandlers.push(handler);
      return () => {
        const index = statusHandlers.indexOf(handler);
        if (index >= 0) {
          statusHandlers.splice(index, 1);
        }
      };
    },
    status(hostId) {
      return entries.get(hostId)?.status ?? "idle";
    },
    error(hostId) {
      return entries.get(hostId)?.error ?? null;
    },
    call(hostId, method, params) {
      const entry = entries.get(hostId);
      if (entry === undefined) {
        return Promise.reject(new Error(`unknown host: ${hostId}`));
      }
      if (entry.connection === null || FINAL.has(entry.status)) {
        return Promise.reject(entry.error ?? new Error("not connected"));
      }
      return entry.connection.call(method, params);
    },
  };
  return api;
}
