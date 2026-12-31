/**
 * One Durable Object per host (plan 0080 D4): host socket auth, peer routing, webhook
 * forwarding and presence. It uses the WebSocket Hibernation API so idle hosts sleep while
 * their sockets stay connected; per-socket attachments hold only routing state (never raw
 * addresses, hook bodies or signalling payloads). Bodies, tokens and push data are never
 * persisted or logged.
 */
import type { EdgeEnv } from "./env.ts";
import {
  encodeHookBody,
  filteredHookHeaders,
  HOOK_TIMEOUT_MS,
  MAX_HOOK_BODY,
} from "./hooks.ts";
import { log } from "./log.ts";
import { parsePresenceQuery } from "./presence.ts";
import { verifyHostHello } from "./signal.ts";

type Pending = {
  resolve: (frame: Record<string, unknown>) => void;
};

type TimerHandle = {
  cancel: () => void;
};

type Deadline = {
  at: number;
  run: () => void;
};

type Peer = {
  id: string;
  ws: WebSocket;
  clientKey: string;
  deviceId: string;
  accepted: boolean;
  pending: Record<string, unknown>[];
  pendingBytes: number;
  acceptTimer?: TimerHandle;
};

type PairPending = {
  id: string;
  ws: WebSocket;
  clientKey: string;
  timer?: TimerHandle;
};

type Host = {
  ws: WebSocket;
  hostId: string;
  authed: boolean;
  authTimer?: TimerHandle;
  peers: Map<string, Peer>;
  pairs: Map<string, PairPending>;
  pending: Map<string, Pending>;
};

type SocketRole = "host" | "peer" | "pair";

type SocketAttachment = {
  role: SocketRole;
  hostId: string;
  authenticated: boolean;
  peerId: string;
  deviceId: string | null;
  accepted: boolean;
  expiresAt: number | null;
  /** Non-raw hashed client address for restored pending-pair rate limits. */
  clientKey: string;
};

const PRESENCE_TIMEOUT_MS = 3_000;
const PEER_AUTH_TIMEOUT_MS = 5_000;
const PEER_ACCEPT_TIMEOUT_MS = 10_000;
const MAX_PENDING_PEER_FRAMES = 16;
const MAX_PENDING_PEER_BYTES = 64 * 1024;
const MAX_WS_MESSAGE_BYTES = 64 * 1024;
const MAX_PENDING_PEERS_PER_CLIENT = 8;
const MAX_PENDING_PEERS_PER_HOST = 64;
const MAX_PENDING_REQUESTS_PER_HOST = 32;
const MAX_PEER_HELLOS_PER_CLIENT_WINDOW = 16;
const MAX_PEER_HELLOS_PER_HOST_WINDOW = 256;
const PEER_HELLO_WINDOW_MS = 10_000;

function randomId(prefix: string): string {
  return `${prefix}_${crypto.randomUUID()}`;
}

/** Hashed rate-limit key; raw client addresses are never stored or logged. */
function addressKey(address: string): string {
  let a = 0x811c9dc5;
  let b = 0x9e3779b9;
  for (let index = 0; index < address.length; index += 1) {
    const code = address.charCodeAt(index);
    a = Math.imul(a ^ code, 0x01000193);
    b = Math.imul(b ^ code, 0x85ebca6b);
  }
  return `${(a >>> 0).toString(16)}:${(b >>> 0).toString(16)}`;
}

const wsDecoder = new TextDecoder();
const wsEncoder = new TextEncoder();

function boundedTextOf(data: unknown): string | null {
  if (typeof data === "string") {
    if (wsEncoder.encode(data).byteLength > MAX_WS_MESSAGE_BYTES) {
      return null;
    }
    return data;
  }
  if (data instanceof ArrayBuffer) {
    if (data.byteLength > MAX_WS_MESSAGE_BYTES) {
      return null;
    }
    return wsDecoder.decode(data);
  }
  if (ArrayBuffer.isView(data)) {
    if (data.byteLength > MAX_WS_MESSAGE_BYTES) {
      return null;
    }
    return wsDecoder.decode(
      new Uint8Array(data.buffer, data.byteOffset, data.byteLength),
    );
  }
  const text = String(data);
  return wsEncoder.encode(text).byteLength > MAX_WS_MESSAGE_BYTES ? null : text;
}

function decodeSegment(value: string): string | null {
  try {
    return decodeURIComponent(value);
  } catch (error) {
    if (error instanceof URIError) {
      return null;
    }
    throw error;
  }
}

function validPairHello(frame: Record<string, unknown>): boolean {
  return (
    typeof frame.pair_id === "string" &&
    frame.pair_id !== "" &&
    frame.pair_id.length <= 128 &&
    typeof frame.nonce === "string" &&
    frame.nonce !== "" &&
    frame.nonce.length <= 128 &&
    typeof frame.ct === "string" &&
    frame.ct !== "" &&
    frame.ct.length <= 16 * 1024
  );
}

function parseObject(text: string): Record<string, unknown> | null {
  try {
    const parsed: unknown = JSON.parse(text);
    if (
      typeof parsed === "object" &&
      parsed !== null &&
      !Array.isArray(parsed)
    ) {
      return parsed as Record<string, unknown>;
    }
  } catch {
    // ignore malformed frames
  }
  return null;
}

function sendJson(ws: WebSocket, value: Record<string, unknown>): boolean {
  try {
    ws.send(JSON.stringify(value));
    return true;
  } catch {
    // socket already closed
    return false;
  }
}

function closeSocket(ws: WebSocket, code: number, reason: string): void {
  try {
    ws.close(code, reason);
  } catch {
    // socket already closed
  }
}

function wsResponse(client: WebSocket): Response {
  return new Response(null, {
    status: 101,
    webSocket: client,
  } as unknown as ResponseInit);
}

function hostAttachment(
  hostId: string,
  authenticated: boolean,
): SocketAttachment {
  return {
    role: "host",
    hostId,
    authenticated,
    peerId: "",
    deviceId: null,
    accepted: false,
    expiresAt: null,
    clientKey: "",
  };
}

function peerAttachment(
  hostId: string,
  authenticated: boolean,
  peerId: string,
  deviceId: string | null,
  accepted: boolean,
): SocketAttachment {
  return {
    role: "peer",
    hostId,
    authenticated,
    peerId,
    deviceId,
    accepted,
    expiresAt: null,
    clientKey: "",
  };
}

function pairAttachment(
  hostId: string,
  peerId: string,
  expiresAt: number,
  clientKey: string,
): SocketAttachment {
  return {
    role: "pair",
    hostId,
    authenticated: false,
    peerId,
    deviceId: null,
    accepted: false,
    expiresAt,
    clientKey,
  };
}

function readAttachment(ws: WebSocket): SocketAttachment | null {
  try {
    const value: unknown = ws.deserializeAttachment();
    if (typeof value !== "object" || value === null || Array.isArray(value)) {
      return null;
    }
    const raw = value as Record<string, unknown>;
    const expiresAt = raw.expiresAt ?? null;
    const clientKey = raw.clientKey ?? "";
    if (
      (raw.role !== "host" && raw.role !== "peer" && raw.role !== "pair") ||
      typeof raw.hostId !== "string" ||
      typeof raw.authenticated !== "boolean" ||
      typeof raw.peerId !== "string" ||
      (raw.deviceId !== null && typeof raw.deviceId !== "string") ||
      typeof raw.accepted !== "boolean" ||
      (expiresAt !== null && typeof expiresAt !== "number") ||
      typeof clientKey !== "string"
    ) {
      return null;
    }
    return {
      role: raw.role,
      hostId: raw.hostId,
      authenticated: raw.authenticated,
      peerId: raw.peerId,
      deviceId: raw.deviceId,
      accepted: raw.accepted,
      expiresAt,
      clientKey,
    };
  } catch {
    return null;
  }
}

function setAttachment(ws: WebSocket, attachment: SocketAttachment): void {
  try {
    ws.serializeAttachment(attachment);
  } catch {
    // socket already closed
  }
}

/** Mark a socket closed/invalid before its close frame so a wake cannot restore it. */
function invalidateAttachment(ws: WebSocket): void {
  setAttachment(ws, peerAttachment("", false, "", null, false));
}

export class HostDO {
  private readonly ctx: DurableObjectState;
  private readonly env: EdgeEnv;
  private host: Host | null = null;
  private readonly hostSockets = new Map<WebSocket, Host>();
  private readonly socketClientKeys = new Map<WebSocket, string>();
  private readonly deadlines = new Set<Deadline>();
  private alarmSync: Promise<void> = Promise.resolve();
  private readonly socketAuthTimers = new Map<WebSocket, TimerHandle>();
  private lastHostHelloTs: number | null = null;
  // The hello windows are only in memory. Cloudflare hibernates an object after 10 idle
  // seconds, so with `PEER_HELLO_WINDOW_MS` at most that long, they have expired by then.
  private hostHelloWindowStart = 0;
  private hostHelloCount = 0;
  private readonly peerHelloWindows = new Map<
    string,
    { start: number; count: number }
  >();
  private readonly hostHelloLoaded: Promise<void>;

  constructor(ctx: DurableObjectState, env: EdgeEnv) {
    this.ctx = ctx;
    this.env = env;
    this.restoreSockets();
    this.hostHelloLoaded = ctx.blockConcurrencyWhile(async () => {
      const stored = await ctx.storage.get<number>("host_last_ts");
      this.lastHostHelloTs = typeof stored === "number" ? stored : null;
      if (this.deadlines.size === 0) {
        const alarm = await ctx.storage.getAlarm();
        if (alarm !== null) {
          await ctx.storage.deleteAlarm();
        }
      }
    });
  }

  /** Rebuild live host/peer routing from hibernated attachments; close stale sockets. */
  private restoreSockets(): void {
    const sockets = this.ctx.getWebSockets();
    const hosts: Array<{ ws: WebSocket; attachment: SocketAttachment }> = [];
    const peers: Array<{ ws: WebSocket; attachment: SocketAttachment }> = [];
    const pairPending: Array<{ ws: WebSocket; attachment: SocketAttachment }> =
      [];
    const rejected: WebSocket[] = [];
    const pairSockets: Array<{
      ws: WebSocket;
      attachment: SocketAttachment;
    }> = [];
    const now = Date.now();
    for (const ws of sockets) {
      const attachment = readAttachment(ws);
      if (attachment === null) {
        rejected.push(ws);
        continue;
      }
      if (attachment.role === "host") {
        if (attachment.authenticated && attachment.hostId !== "") {
          hosts.push({ ws, attachment });
        } else {
          rejected.push(ws);
        }
      } else if (attachment.role === "peer") {
        if (
          attachment.accepted &&
          attachment.authenticated &&
          attachment.hostId !== "" &&
          attachment.peerId !== "" &&
          attachment.deviceId !== null
        ) {
          peers.push({ ws, attachment });
        } else {
          rejected.push(ws);
        }
      } else if (attachment.role === "pair") {
        if (
          attachment.hostId !== "" &&
          attachment.peerId !== "" &&
          attachment.expiresAt !== null &&
          attachment.expiresAt > now
        ) {
          pairPending.push({ ws, attachment });
        } else {
          pairSockets.push({ ws, attachment });
        }
      } else {
        rejected.push(ws);
      }
    }
    const active = hosts.pop();
    const orphanPeers: WebSocket[] = [];
    for (const extra of hosts) {
      invalidateAttachment(extra.ws);
      closeSocket(extra.ws, 1000, "replaced");
      this.replyClose(extra.ws, 1000, "replaced");
    }
    if (active !== undefined) {
      const host: Host = {
        ws: active.ws,
        hostId: active.attachment.hostId,
        authed: true,
        peers: new Map(),
        pairs: new Map(),
        pending: new Map(),
      };
      this.host = host;
      this.hostSockets.set(host.ws, host);
      for (const entry of peers) {
        if (entry.attachment.hostId !== host.hostId) {
          orphanPeers.push(entry.ws);
          continue;
        }
        const restored: Peer = {
          id: entry.attachment.peerId,
          ws: entry.ws,
          clientKey: "",
          deviceId: entry.attachment.deviceId ?? "",
          accepted: true,
          pending: [],
          pendingBytes: 0,
        };
        host.peers.set(restored.id, restored);
      }
      for (const entry of pairPending) {
        if (entry.attachment.hostId !== host.hostId) {
          pairSockets.push(entry);
          continue;
        }
        const restored: PairPending = {
          id: entry.attachment.peerId,
          ws: entry.ws,
          clientKey: entry.attachment.clientKey,
        };
        restored.timer = this.startDeadlineAt(
          entry.attachment.expiresAt ?? now,
          () => {
            const current = this.host;
            if (
              current === null ||
              current.pairs.get(restored.id) !== restored
            ) {
              return;
            }
            current.pairs.delete(restored.id);
            sendJson(current.ws, { t: "pair.cancel", peer: restored.id });
            sendJson(restored.ws, { t: "pair.reject" });
            this.endSocket(restored.ws, 4001, "unauthorized");
          },
        );
        host.pairs.set(restored.id, restored);
      }
    } else {
      for (const entry of peers) {
        orphanPeers.push(entry.ws);
      }
      for (const entry of pairPending) {
        pairSockets.push(entry);
      }
    }
    for (const ws of orphanPeers) {
      invalidateAttachment(ws);
      closeSocket(ws, 1011, "host_closed");
      this.replyClose(ws, 1011, "host_closed");
    }
    for (const entry of pairSockets) {
      if (
        this.host !== null &&
        entry.attachment.hostId === this.host.hostId &&
        entry.attachment.peerId !== ""
      ) {
        sendJson(this.host.ws, {
          t: "pair.cancel",
          peer: entry.attachment.peerId,
        });
      }
      sendJson(entry.ws, { t: "pair.reject" });
      invalidateAttachment(entry.ws);
      closeSocket(entry.ws, 4001, "unauthorized");
      this.replyClose(entry.ws, 4001, "unauthorized");
    }
    for (const ws of rejected) {
      invalidateAttachment(ws);
      closeSocket(ws, 4001, "unauthorized");
      this.replyClose(ws, 4001, "unauthorized");
    }
  }

  async fetch(request: Request): Promise<Response> {
    const url = new URL(request.url);
    const path = url.pathname;
    if (path.startsWith("/v1/hooks/")) {
      return this.handleHook(request, path);
    }
    if (path.startsWith("/v1/presence/")) {
      return this.handlePresence(request, url);
    }
    if (path.startsWith("/v1/known/")) {
      const deviceId = url.searchParams.get("device_id") ?? "";
      const known =
        this.host !== null &&
        [...this.host.peers.values()].some(
          (peer) => peer.accepted && peer.deviceId === deviceId,
        );
      return Response.json({ known });
    }
    if (path.startsWith("/v1/host/")) {
      const hostId = decodeSegment(path.slice("/v1/host/".length));
      if (hostId === null || hostId === "") {
        return Response.json({ error: "not_found" }, { status: 404 });
      }
      return this.openHost(hostId);
    }
    if (path.startsWith("/v1/peer/")) {
      return this.openPeer(
        addressKey(request.headers.get("CF-Connecting-IP") ?? ""),
      );
    }
    return Response.json({ error: "not_found" }, { status: 404 });
  }

  /**
   * Short handshake deadline stored as an alarm so it survives hibernation and runs in an
   * event context; completed handshakes cancel it so idle keepalives never wake the object.
   */
  private startDeadlineAt(at: number, fn: () => void): TimerHandle {
    const deadline: Deadline = { at, run: fn };
    this.deadlines.add(deadline);
    this.queueAlarmSync();
    return {
      cancel: () => {
        this.deadlines.delete(deadline);
        this.queueAlarmSync();
      },
    };
  }

  private startTimer(ms: number, fn: () => void): TimerHandle {
    return this.startDeadlineAt(Date.now() + ms, fn);
  }

  private stopTimer(timer: TimerHandle | undefined): void {
    timer?.cancel();
  }

  private queueAlarmSync(): void {
    this.alarmSync = this.alarmSync
      .then(async () => {
        let earliest: number | null = null;
        for (const deadline of this.deadlines) {
          if (earliest === null || deadline.at < earliest) {
            earliest = deadline.at;
          }
        }
        try {
          if (earliest === null) {
            await this.ctx.storage.deleteAlarm();
          } else {
            await this.ctx.storage.setAlarm(earliest);
          }
        } catch {
          // storage unavailable during teardown
        }
      })
      .catch(() => undefined);
  }

  async alarm(): Promise<void> {
    const now = Date.now();
    for (const deadline of [...this.deadlines]) {
      if (deadline.at <= now) {
        this.deadlines.delete(deadline);
        deadline.run();
      }
    }
    if (this.deadlines.size > 0) {
      this.queueAlarmSync();
    }
    // Let queued close frames leave before the alarm event finishes.
    await Promise.all([
      this.alarmSync,
      new Promise<void>((resolve) => setTimeout(resolve, 100)),
    ]);
  }

  private clearSocketAuthTimer(ws: WebSocket): void {
    const timer = this.socketAuthTimers.get(ws);
    if (timer !== undefined) {
      timer.cancel();
      this.socketAuthTimers.delete(ws);
    }
  }

  /** Server-initiated close: clean maps/timers, invalidate the attachment, then close. */
  private endSocket(ws: WebSocket, code: number, reason: string): void {
    this.cleanupSocket(ws);
    invalidateAttachment(ws);
    closeSocket(ws, code, reason);
  }

  private closeHostPeersAndPairs(
    host: Host,
    code: number,
    reason: string,
  ): void {
    for (const peer of host.peers.values()) {
      this.stopTimer(peer.acceptTimer);
      peer.acceptTimer = undefined;
      invalidateAttachment(peer.ws);
      closeSocket(peer.ws, code, reason);
    }
    host.peers.clear();
    for (const pair of host.pairs.values()) {
      this.stopTimer(pair.timer);
      pair.timer = undefined;
      sendJson(host.ws, { t: "pair.cancel", peer: pair.id });
      invalidateAttachment(pair.ws);
      closeSocket(pair.ws, code, reason);
    }
    host.pairs.clear();
    for (const pending of host.pending.values()) {
      pending.resolve({ t: "error" });
    }
    host.pending.clear();
  }

  private replaceHost(host: Host): void {
    const previous = this.host;
    if (previous !== null && previous !== host) {
      this.hostSockets.delete(previous.ws);
      this.stopTimer(previous.authTimer);
      previous.authTimer = undefined;
      // Clear the old socket's attachment so it can never be restored as the host.
      invalidateAttachment(previous.ws);
      closeSocket(previous.ws, 1000, "replaced");
      this.closeHostPeersAndPairs(previous, 1011, "host_closed");
    }
    this.host = host;
    this.hostSockets.set(host.ws, host);
  }

  private openHost(hostId: string): Response {
    // The candidate is unauthenticated until its hello verifies; it must not disturb the
    // active host socket or accept peer routes before then (MC-a54c47).
    const pair = new WebSocketPair();
    const client = pair[0];
    const server = pair[1];
    this.ctx.acceptWebSocket(server, ["host"]);
    setAttachment(server, hostAttachment(hostId, false));
    const host: Host = {
      ws: server,
      hostId,
      authed: false,
      peers: new Map(),
      pairs: new Map(),
      pending: new Map(),
    };
    this.hostSockets.set(server, host);
    host.authTimer = this.startTimer(5_000, () => {
      if (!host.authed) {
        this.endSocket(host.ws, 4001, "unauthorized");
      }
    });
    return wsResponse(client);
  }

  private allowPeerHello(clientKey: string): boolean {
    const now = Date.now();
    if (now - this.hostHelloWindowStart >= PEER_HELLO_WINDOW_MS) {
      this.hostHelloWindowStart = now;
      this.hostHelloCount = 0;
    }
    if (this.hostHelloCount >= MAX_PEER_HELLOS_PER_HOST_WINDOW) {
      return false;
    }
    const window = this.peerHelloWindows.get(clientKey);
    if (window === undefined || now - window.start >= PEER_HELLO_WINDOW_MS) {
      if (this.peerHelloWindows.size > 1024) {
        for (const [key, item] of this.peerHelloWindows) {
          if (now - item.start >= PEER_HELLO_WINDOW_MS) {
            this.peerHelloWindows.delete(key);
          }
        }
      }
      this.peerHelloWindows.set(clientKey, { start: now, count: 1 });
    } else {
      if (window.count >= MAX_PEER_HELLOS_PER_CLIENT_WINDOW) {
        return false;
      }
      window.count += 1;
    }
    this.hostHelloCount += 1;
    return true;
  }

  private openPeer(clientKey: string): Response {
    const pair = new WebSocketPair();
    const client = pair[0];
    const server = pair[1];
    this.ctx.acceptWebSocket(server, ["peer"]);
    setAttachment(server, peerAttachment("", false, "", null, false));
    this.socketClientKeys.set(server, clientKey);
    const authTimer = this.startTimer(PEER_AUTH_TIMEOUT_MS, () => {
      const att = readAttachment(server);
      if (att?.role === "peer" && att.peerId === "") {
        this.endSocket(server, 4001, "unauthorized");
      }
    });
    this.socketAuthTimers.set(server, authTimer);
    return wsResponse(client);
  }

  private peerPendingCounts(
    host: Host,
    clientKey: string,
  ): {
    forClient: number;
    total: number;
  } {
    const pendingPeers = [...host.peers.values()].filter(
      (item) => !item.accepted,
    );
    return {
      forClient:
        pendingPeers.filter((item) => item.clientKey === clientKey).length +
        [...host.pairs.values()].filter((item) => item.clientKey === clientKey)
          .length,
      total: pendingPeers.length + host.pairs.size,
    };
  }

  async webSocketMessage(
    ws: WebSocket,
    message: string | ArrayBuffer,
  ): Promise<void> {
    const text = boundedTextOf(message);
    if (text === null) {
      this.endSocket(ws, 1009, "message_too_big");
      return;
    }
    const attachment = readAttachment(ws);
    if (attachment?.role === "host") {
      const host = this.host?.ws === ws ? this.host : this.hostSockets.get(ws);
      if (host === undefined) {
        this.endSocket(ws, 4001, "unauthorized");
        return;
      }
      await this.onHostMessage(host, text);
      return;
    }
    if (attachment?.role === "peer" || attachment?.role === "pair") {
      await this.onPeerSocketMessage(ws, attachment, text);
      return;
    }
    this.endSocket(ws, 4001, "unauthorized");
  }

  async webSocketClose(
    ws: WebSocket,
    code: number,
    reason: string,
    _wasClean: boolean,
  ): Promise<void> {
    this.cleanupSocket(ws);
    this.replyClose(ws, code, reason);
  }

  async webSocketError(ws: WebSocket, _error: unknown): Promise<void> {
    this.cleanupSocket(ws);
    invalidateAttachment(ws);
    closeSocket(ws, 1011, "error");
  }

  private replyClose(ws: WebSocket, code: number, reason: string): void {
    try {
      if (
        code >= 1000 &&
        code < 5000 &&
        ![1004, 1005, 1006, 1015].includes(code)
      ) {
        ws.close(code, reason);
      } else {
        ws.close();
      }
    } catch {
      // already closed
    }
  }

  private cleanupSocket(ws: WebSocket): void {
    this.clearSocketAuthTimer(ws);
    this.socketClientKeys.delete(ws);
    const candidate = this.hostSockets.get(ws);
    if (candidate !== undefined) {
      this.hostSockets.delete(ws);
      this.stopTimer(candidate.authTimer);
      candidate.authTimer = undefined;
      if (this.host === candidate) {
        this.host = null;
        this.closeHostPeersAndPairs(candidate, 1011, "host_closed");
      }
      invalidateAttachment(ws);
      return;
    }
    const attachment = readAttachment(ws);
    const host = this.host;
    if (host !== null && attachment !== null) {
      if (attachment.role === "peer" && attachment.peerId !== "") {
        const peer = host.peers.get(attachment.peerId);
        if (peer !== undefined && peer.ws === ws) {
          this.stopTimer(peer.acceptTimer);
          peer.acceptTimer = undefined;
          host.peers.delete(peer.id);
          sendJson(host.ws, { t: "peer.gone", peer: peer.id });
        }
      } else if (attachment.role === "pair") {
        const pending = host.pairs.get(attachment.peerId);
        if (pending !== undefined && pending.ws === ws) {
          this.stopTimer(pending.timer);
          pending.timer = undefined;
          host.pairs.delete(pending.id);
          sendJson(host.ws, { t: "pair.cancel", peer: pending.id });
        }
      }
    }
    invalidateAttachment(ws);
  }

  private async onPeerSocketMessage(
    ws: WebSocket,
    attachment: SocketAttachment,
    rawText: string,
  ): Promise<void> {
    const host = this.host;
    if (attachment.role === "pair") {
      if (host !== null) {
        const pending = host.pairs.get(attachment.peerId);
        if (pending !== undefined && pending.ws === ws) {
          this.stopTimer(pending.timer);
          pending.timer = undefined;
          host.pairs.delete(pending.id);
          sendJson(host.ws, { t: "pair.cancel", peer: pending.id });
        }
      }
      sendJson(ws, { t: "pair.reject" });
      this.endSocket(ws, 4001, "unauthorized");
      return;
    }
    const frame = parseObject(rawText);
    if (frame === null) {
      return;
    }
    if (attachment.peerId === "") {
      if (host === null || !host.authed) {
        this.clearSocketAuthTimer(ws);
        if (frame.t === "pair.hello") {
          sendJson(ws, { t: "pair.reject" });
          this.endSocket(ws, 4001, "unauthorized");
        } else {
          this.endSocket(ws, 1011, "host_offline");
        }
        return;
      }
      if (frame.t === "pair.hello") {
        this.clearSocketAuthTimer(ws);
        if (!validPairHello(frame)) {
          sendJson(ws, { t: "pair.reject" });
          this.endSocket(ws, 4001, "unauthorized");
          return;
        }
        const clientKey = this.socketClientKeys.get(ws) ?? "";
        const counts = this.peerPendingCounts(host, clientKey);
        if (
          counts.forClient >= MAX_PENDING_PEERS_PER_CLIENT ||
          counts.total >= MAX_PENDING_PEERS_PER_HOST ||
          !this.allowPeerHello(clientKey)
        ) {
          this.endSocket(ws, 1011, "busy");
          return;
        }
        const created: PairPending = {
          id: randomId("peer"),
          ws,
          clientKey,
        };
        const expiresAt = Date.now() + PEER_ACCEPT_TIMEOUT_MS;
        created.timer = this.startDeadlineAt(expiresAt, () => {
          if (host.pairs.get(created.id) !== created) {
            return;
          }
          host.pairs.delete(created.id);
          sendJson(host.ws, { t: "pair.cancel", peer: created.id });
          sendJson(created.ws, { t: "pair.reject" });
          this.endSocket(created.ws, 4001, "unauthorized");
        });
        host.pairs.set(created.id, created);
        setAttachment(
          ws,
          pairAttachment(host.hostId, created.id, expiresAt, clientKey),
        );
        sendJson(host.ws, { t: "pair.hello", peer: created.id, hello: frame });
        return;
      }
      if (
        frame.t !== "hello" ||
        typeof frame.device_id !== "string" ||
        frame.device_id === ""
      ) {
        this.clearSocketAuthTimer(ws);
        this.endSocket(ws, 4001, "unauthorized");
        return;
      }
      this.clearSocketAuthTimer(ws);
      const clientKey = this.socketClientKeys.get(ws) ?? "";
      const counts = this.peerPendingCounts(host, clientKey);
      if (
        counts.forClient >= MAX_PENDING_PEERS_PER_CLIENT ||
        counts.total >= MAX_PENDING_PEERS_PER_HOST ||
        !this.allowPeerHello(clientKey)
      ) {
        this.endSocket(ws, 1011, "busy");
        return;
      }
      const created: Peer = {
        id: randomId("peer"),
        ws,
        clientKey,
        deviceId: frame.device_id,
        accepted: false,
        pending: [],
        pendingBytes: 0,
        acceptTimer: this.startTimer(PEER_ACCEPT_TIMEOUT_MS, () => {
          if (!created.accepted) {
            this.endSocket(ws, 4001, "unauthorized");
          }
        }),
      };
      host.peers.set(created.id, created);
      setAttachment(
        ws,
        peerAttachment(host.hostId, false, created.id, created.deviceId, false),
      );
      sendJson(host.ws, {
        t: "peer.hello",
        peer: created.id,
        hello: frame,
      });
      return;
    }
    if (host === null) {
      return;
    }
    const peer = host.peers.get(attachment.peerId);
    if (peer === undefined || peer.ws !== ws) {
      return;
    }
    if (!peer.accepted) {
      peer.pendingBytes += rawText.length;
      if (
        peer.pending.length >= MAX_PENDING_PEER_FRAMES ||
        peer.pendingBytes > MAX_PENDING_PEER_BYTES
      ) {
        this.endSocket(ws, 4001, "unauthorized");
        return;
      }
      peer.pending.push(frame);
      return;
    }
    sendJson(host.ws, { t: "signal", peer: peer.id, signal: frame });
  }

  private async onHostMessage(host: Host, text: string): Promise<void> {
    const frame = parseObject(text);
    if (frame === null) {
      return;
    }
    if (!host.authed) {
      if (frame.t !== "hello") {
        this.endSocket(host.ws, 4001, "unauthorized");
        return;
      }
      const ts = frame.ts;
      if (
        frame.host_id !== host.hostId ||
        typeof ts !== "number" ||
        !Number.isInteger(ts) ||
        typeof frame.sig !== "string"
      ) {
        this.endSocket(host.ws, 4001, "unauthorized");
        return;
      }
      await this.hostHelloLoaded;
      if (this.lastHostHelloTs !== null && ts <= this.lastHostHelloTs) {
        this.endSocket(host.ws, 4001, "unauthorized");
        return;
      }
      const ok = await verifyHostHello(this.env, host.hostId, ts, frame.sig);
      if (!ok) {
        this.endSocket(host.ws, 4001, "unauthorized");
        return;
      }
      if (this.lastHostHelloTs !== null && ts <= this.lastHostHelloTs) {
        this.endSocket(host.ws, 4001, "unauthorized");
        return;
      }
      this.lastHostHelloTs = ts;
      await this.ctx.storage.put("host_last_ts", ts);
      host.authed = true;
      this.stopTimer(host.authTimer);
      host.authTimer = undefined;
      setAttachment(host.ws, hostAttachment(host.hostId, true));
      this.replaceHost(host);
      log("host.authenticated", { host_id: host.hostId });
      sendJson(host.ws, { t: "hello.ok" });
      return;
    }
    if (frame.t === "pair.paired" || frame.t === "pair.reject") {
      const pairId = typeof frame.peer === "string" ? frame.peer : "";
      const pending = host.pairs.get(pairId);
      if (pending === undefined) {
        if (frame.t === "pair.paired") {
          sendJson(host.ws, { t: "pair.cancel", peer: pairId });
        }
        return;
      }
      this.stopTimer(pending.timer);
      pending.timer = undefined;
      host.pairs.delete(pairId);
      if (
        frame.t === "pair.paired" &&
        typeof frame.ct === "string" &&
        frame.ct !== "" &&
        typeof frame.sig === "string" &&
        frame.sig !== ""
      ) {
        const delivered = sendJson(pending.ws, {
          t: "pair.paired",
          ct: frame.ct,
          sig: frame.sig,
        });
        sendJson(host.ws, {
          t: delivered ? "pair.delivered" : "pair.cancel",
          peer: pairId,
        });
        this.endSocket(
          pending.ws,
          delivered ? 1000 : 4001,
          delivered ? "paired" : "unauthorized",
        );
      } else {
        sendJson(pending.ws, { t: "pair.reject" });
        if (frame.t === "pair.paired") {
          sendJson(host.ws, { t: "pair.cancel", peer: pairId });
        }
        this.endSocket(pending.ws, 4001, "unauthorized");
      }
      return;
    }
    if (
      frame.t === "peer.accept" ||
      frame.t === "peer.reject" ||
      frame.t === "peer.retry"
    ) {
      const peerId = typeof frame.peer === "string" ? frame.peer : "";
      const peer = host.peers.get(peerId);
      if (peer === undefined) {
        return;
      }
      this.stopTimer(peer.acceptTimer);
      peer.acceptTimer = undefined;
      if (frame.t === "peer.accept") {
        peer.accepted = true;
        setAttachment(
          peer.ws,
          peerAttachment(host.hostId, true, peer.id, peer.deviceId, true),
        );
        sendJson(peer.ws, { t: "peer.accepted" });
        const queued = peer.pending.splice(0);
        for (const signal of queued) {
          sendJson(host.ws, { t: "signal", peer: peer.id, signal });
        }
      } else {
        host.peers.delete(peerId);
        if (frame.t === "peer.retry") {
          sendJson(peer.ws, { t: "peer.retry" });
          this.endSocket(peer.ws, 1011, "retry");
        } else {
          sendJson(peer.ws, { t: "peer.rejected" });
          this.endSocket(peer.ws, 4001, "unauthorized");
        }
      }
      return;
    }
    if (frame.t === "peer.close") {
      const peerId = typeof frame.peer === "string" ? frame.peer : "";
      const peer = host.peers.get(peerId);
      if (peer === undefined) {
        return;
      }
      this.stopTimer(peer.acceptTimer);
      peer.acceptTimer = undefined;
      host.peers.delete(peerId);
      const rawCode = frame.code;
      const code =
        typeof rawCode === "number" &&
        Number.isInteger(rawCode) &&
        rawCode >= 1000 &&
        rawCode <= 4999
          ? rawCode
          : 1000;
      const reason =
        typeof frame.reason === "string" && frame.reason !== ""
          ? frame.reason.slice(0, 120)
          : "closed";
      this.endSocket(peer.ws, code, reason);
      return;
    }
    if (frame.t === "signal") {
      const peerId = typeof frame.peer === "string" ? frame.peer : "";
      const peer = host.peers.get(peerId);
      if (peer === undefined || !peer.accepted) {
        return;
      }
      const signal = frame.signal;
      if (typeof signal === "object" && signal !== null) {
        sendJson(peer.ws, signal as Record<string, unknown>);
      }
      return;
    }
    if (frame.t === "hook.response" || frame.t === "presence.result") {
      const id = typeof frame.id === "string" ? frame.id : "";
      const pending = host.pending.get(id);
      if (pending !== undefined) {
        host.pending.delete(id);
        pending.resolve(frame);
      }
    }
  }

  private waitFor(
    host: Host,
    id: string,
    timeoutMs: number,
  ): Promise<Record<string, unknown>> | null {
    if (host.pending.size >= MAX_PENDING_REQUESTS_PER_HOST) {
      return null;
    }
    return new Promise((resolve) => {
      const timer = setTimeout(() => {
        host.pending.delete(id);
        resolve({ t: "timeout" });
      }, timeoutMs);
      host.pending.set(id, {
        resolve: (frame) => {
          clearTimeout(timer);
          resolve(frame);
        },
      });
    });
  }

  private async handleHook(request: Request, path: string): Promise<Response> {
    const parts = path.split("/").filter((item) => item !== "");
    // /v1/hooks/<host_id>/<route_id>
    const routeId = parts[3] ?? "";
    if (routeId === "") {
      return Response.json({ error: "not_found" }, { status: 404 });
    }
    const raw = new Uint8Array(await request.arrayBuffer());
    if (raw.length > MAX_HOOK_BODY) {
      return Response.json({ error: "body_too_large" }, { status: 413 });
    }
    const host = this.host;
    if (host === null || !host.authed) {
      return Response.json({ error: "host_offline" }, { status: 503 });
    }
    const id = randomId("req");
    const waiting = this.waitFor(host, id, HOOK_TIMEOUT_MS);
    if (waiting === null) {
      return Response.json({ error: "host_busy" }, { status: 503 });
    }
    sendJson(host.ws, {
      t: "hook",
      id,
      route_id: routeId,
      headers: filteredHookHeaders(request.headers),
      body: encodeHookBody(raw),
    });
    const frame = await waiting;
    if (frame.t === "timeout") {
      return Response.json({ error: "host_timeout" }, { status: 504 });
    }
    const status =
      typeof frame.status === "number" &&
      frame.status >= 100 &&
      frame.status <= 599
        ? frame.status
        : 502;
    const body = typeof frame.body === "string" ? frame.body : "";
    return new Response(body, { status });
  }

  private async handlePresence(_request: Request, url: URL): Promise<Response> {
    const query = parsePresenceQuery(url);
    if (query === null) {
      return Response.json({ error: "invalid_signature" }, { status: 401 });
    }
    const host = this.host;
    const hostId = decodeSegment(url.pathname.slice("/v1/presence/".length));
    if (hostId === null || hostId === "") {
      return Response.json({ error: "not_found" }, { status: 404 });
    }
    if (host === null || !host.authed) {
      return Response.json({ error: "host_offline" }, { status: 503 });
    }
    const id = randomId("pres");
    const waiting = this.waitFor(host, id, PRESENCE_TIMEOUT_MS);
    if (waiting === null) {
      return Response.json({ error: "host_busy" }, { status: 503 });
    }
    sendJson(host.ws, {
      t: "presence.query",
      id,
      device_id: query.deviceId,
      ts: query.ts,
      nonce: query.nonce,
      sig: query.sig,
    });
    const frame = await waiting;
    if (frame.t === "timeout") {
      return Response.json({ error: "host_timeout" }, { status: 504 });
    }
    return Response.json({
      online: frame.online === true,
      host_id: hostId,
    });
  }
}
