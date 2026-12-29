/**
 * One Durable Object per host (plan 0080 D4): host socket auth, peer routing, webhook
 * forwarding and presence. It stores routing only; bodies, tokens and push data are never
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

type Peer = {
  id: string;
  ws: WebSocket;
  clientKey: string;
  deviceId: string;
  accepted: boolean;
  pending: Record<string, unknown>[];
  pendingBytes: number;
  acceptTimer?: ReturnType<typeof setTimeout>;
};

type PairPending = {
  id: string;
  ws: WebSocket;
  clientKey: string;
  timer?: ReturnType<typeof setTimeout>;
};

type Host = {
  ws: WebSocket;
  hostId: string;
  authed: boolean;
  authTimer?: ReturnType<typeof setTimeout>;
  peers: Map<string, Peer>;
  pairs: Map<string, PairPending>;
  pending: Map<string, Pending>;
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

/** In-memory rate-limit key only; raw client addresses are never stored or logged. */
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

function closePendingPairs(host: Host, code: number, reason: string): void {
  for (const pair of host.pairs.values()) {
    if (pair.timer !== undefined) {
      clearTimeout(pair.timer);
      pair.timer = undefined;
    }
    closeSocket(pair.ws, code, reason);
  }
  host.pairs.clear();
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

function acceptSocket(ws: WebSocket): void {
  (ws as unknown as { accept(): void }).accept();
}

function sendJson(ws: WebSocket, value: Record<string, unknown>): void {
  try {
    ws.send(JSON.stringify(value));
  } catch {
    // socket already closed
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

export class HostDO {
  private readonly ctx: DurableObjectState;
  private readonly env: EdgeEnv;
  private host: Host | null = null;
  private lastHostHelloTs: number | null = null;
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
    this.hostHelloLoaded = ctx.blockConcurrencyWhile(async () => {
      const stored = await ctx.storage.get<number>("host_last_ts");
      this.lastHostHelloTs = typeof stored === "number" ? stored : null;
    });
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

  private replaceHost(host: Host): void {
    const previous = this.host;
    if (previous !== null && previous !== host) {
      closeSocket(previous.ws, 1000, "replaced");
      for (const peer of previous.peers.values()) {
        closeSocket(peer.ws, 1011, "host_closed");
      }
      previous.peers.clear();
      closePendingPairs(previous, 1011, "host_closed");
      for (const pending of previous.pending.values()) {
        pending.resolve({ t: "error" });
      }
      previous.pending.clear();
    }
    this.host = host;
  }

  private openHost(hostId: string): Response {
    // The candidate is unauthenticated until its hello verifies; it must not disturb the
    // active host socket or accept peer routes before then (MC-a54c47).
    const pair = new WebSocketPair();
    const client = pair[0];
    const server = pair[1];
    acceptSocket(server);
    const host: Host = {
      ws: server,
      hostId,
      authed: false,
      peers: new Map(),
      pairs: new Map(),
      pending: new Map(),
    };
    host.authTimer = setTimeout(() => {
      if (!host.authed) {
        closeSocket(server, 4001, "unauthorized");
      }
    }, 5_000);
    server.addEventListener("message", (event: MessageEvent) => {
      const text = boundedTextOf(event.data);
      if (text === null) {
        closeSocket(server, 1009, "message_too_big");
        return;
      }
      void this.onHostMessage(host, text);
    });
    server.addEventListener("close", () => {
      if (host.authTimer !== undefined) {
        clearTimeout(host.authTimer);
        host.authTimer = undefined;
      }
      if (this.host === host) {
        this.host = null;
      }
      for (const peer of host.peers.values()) {
        closeSocket(peer.ws, 1011, "host_closed");
      }
      host.peers.clear();
      closePendingPairs(host, 1011, "host_closed");
      for (const pending of host.pending.values()) {
        pending.resolve({ t: "error" });
      }
      host.pending.clear();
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
    acceptSocket(server);
    let peer: Peer | null = null;
    let pairing: PairPending | null = null;
    const authTimer = setTimeout(() => {
      if (peer === null && pairing === null) {
        closeSocket(server, 4001, "unauthorized");
      }
    }, PEER_AUTH_TIMEOUT_MS);
    server.addEventListener("message", (event: MessageEvent) => {
      const rawText = boundedTextOf(event.data);
      if (rawText === null) {
        closeSocket(server, 1009, "message_too_big");
        return;
      }
      const frame = parseObject(rawText);
      if (frame === null) {
        return;
      }
      if (pairing !== null) {
        // A pairing peer never becomes a signalling peer; refuse any extra frame.
        if (pairing.timer !== undefined) {
          clearTimeout(pairing.timer);
          pairing.timer = undefined;
        }
        this.host?.pairs.delete(pairing.id);
        sendJson(server, { t: "pair.reject" });
        closeSocket(server, 4001, "unauthorized");
        return;
      }
      const host = this.host;
      if (peer === null && frame.t === "pair.hello") {
        if (host === null || !host.authed || !validPairHello(frame)) {
          clearTimeout(authTimer);
          sendJson(server, { t: "pair.reject" });
          closeSocket(server, 4001, "unauthorized");
          return;
        }
        const pendingPeers = [...host.peers.values()].filter(
          (item) => !item.accepted,
        );
        const pendingForClient =
          pendingPeers.filter((item) => item.clientKey === clientKey).length +
          [...host.pairs.values()].filter(
            (item) => item.clientKey === clientKey,
          ).length;
        if (
          pendingForClient >= MAX_PENDING_PEERS_PER_CLIENT ||
          pendingPeers.length + host.pairs.size >= MAX_PENDING_PEERS_PER_HOST ||
          !this.allowPeerHello(clientKey)
        ) {
          clearTimeout(authTimer);
          closeSocket(server, 1011, "busy");
          return;
        }
        clearTimeout(authTimer);
        const created: PairPending = {
          id: randomId("peer"),
          ws: server,
          clientKey,
        };
        created.timer = setTimeout(() => {
          if (host.pairs.get(created.id) !== created) {
            return;
          }
          host.pairs.delete(created.id);
          sendJson(created.ws, { t: "pair.reject" });
          closeSocket(created.ws, 4001, "unauthorized");
        }, PEER_ACCEPT_TIMEOUT_MS);
        pairing = created;
        host.pairs.set(created.id, created);
        sendJson(host.ws, { t: "pair.hello", peer: created.id, hello: frame });
        return;
      }
      if (host === null || !host.authed) {
        closeSocket(server, 1011, "host_offline");
        return;
      }
      if (peer === null) {
        if (
          frame.t !== "hello" ||
          typeof frame.device_id !== "string" ||
          frame.device_id === ""
        ) {
          closeSocket(server, 4001, "unauthorized");
          return;
        }
        const pending = [...host.peers.values()].filter(
          (item) => !item.accepted,
        );
        const pendingForClient =
          pending.filter((item) => item.clientKey === clientKey).length +
          [...host.pairs.values()].filter(
            (item) => item.clientKey === clientKey,
          ).length;
        if (
          pendingForClient >= MAX_PENDING_PEERS_PER_CLIENT ||
          pending.length + host.pairs.size >= MAX_PENDING_PEERS_PER_HOST ||
          !this.allowPeerHello(clientKey)
        ) {
          clearTimeout(authTimer);
          closeSocket(server, 1011, "busy");
          return;
        }
        clearTimeout(authTimer);
        const created: Peer = {
          id: randomId("peer"),
          ws: server,
          clientKey,
          deviceId: frame.device_id,
          accepted: false,
          pending: [],
          pendingBytes: 0,
          acceptTimer: setTimeout(() => {
            if (!created.accepted) {
              closeSocket(server, 4001, "unauthorized");
            }
          }, PEER_ACCEPT_TIMEOUT_MS),
        };
        peer = created;
        host.peers.set(created.id, created);
        sendJson(host.ws, {
          t: "peer.hello",
          peer: created.id,
          hello: frame,
        });
        return;
      }
      if (!peer.accepted) {
        peer.pendingBytes += rawText.length;
        if (
          peer.pending.length >= MAX_PENDING_PEER_FRAMES ||
          peer.pendingBytes > MAX_PENDING_PEER_BYTES
        ) {
          closeSocket(server, 4001, "unauthorized");
          return;
        }
        peer.pending.push(frame);
        return;
      }
      sendJson(host.ws, { t: "signal", peer: peer.id, signal: frame });
    });
    server.addEventListener("close", () => {
      clearTimeout(authTimer);
      const host = this.host;
      if (pairing !== null) {
        if (pairing.timer !== undefined) {
          clearTimeout(pairing.timer);
          pairing.timer = undefined;
        }
        if (host !== null) {
          host.pairs.delete(pairing.id);
        }
      }
      if (peer !== null && peer.acceptTimer !== undefined) {
        clearTimeout(peer.acceptTimer);
        peer.acceptTimer = undefined;
      }
      if (host !== null && peer !== null) {
        host.peers.delete(peer.id);
        sendJson(host.ws, { t: "peer.gone", peer: peer.id });
      }
    });
    return wsResponse(client);
  }

  private async onHostMessage(host: Host, text: string): Promise<void> {
    const frame = parseObject(text);
    if (frame === null) {
      return;
    }
    if (!host.authed) {
      if (frame.t !== "hello") {
        closeSocket(host.ws, 4001, "unauthorized");
        return;
      }
      const ts = frame.ts;
      if (
        frame.host_id !== host.hostId ||
        typeof ts !== "number" ||
        !Number.isInteger(ts) ||
        typeof frame.sig !== "string"
      ) {
        closeSocket(host.ws, 4001, "unauthorized");
        return;
      }
      await this.hostHelloLoaded;
      if (this.lastHostHelloTs !== null && ts <= this.lastHostHelloTs) {
        closeSocket(host.ws, 4001, "unauthorized");
        return;
      }
      const ok = await verifyHostHello(this.env, host.hostId, ts, frame.sig);
      if (!ok) {
        closeSocket(host.ws, 4001, "unauthorized");
        return;
      }
      if (this.lastHostHelloTs !== null && ts <= this.lastHostHelloTs) {
        closeSocket(host.ws, 4001, "unauthorized");
        return;
      }
      this.lastHostHelloTs = ts;
      await this.ctx.storage.put("host_last_ts", ts);
      host.authed = true;
      if (host.authTimer !== undefined) {
        clearTimeout(host.authTimer);
        host.authTimer = undefined;
      }
      this.replaceHost(host);
      log("host.authenticated", { host_id: host.hostId });
      sendJson(host.ws, { t: "hello.ok" });
      return;
    }
    if (frame.t === "pair.paired" || frame.t === "pair.reject") {
      const pairId = typeof frame.peer === "string" ? frame.peer : "";
      const pending = host.pairs.get(pairId);
      if (pending === undefined) {
        return;
      }
      if (pending.timer !== undefined) {
        clearTimeout(pending.timer);
        pending.timer = undefined;
      }
      host.pairs.delete(pairId);
      if (
        frame.t === "pair.paired" &&
        typeof frame.ct === "string" &&
        frame.ct !== "" &&
        typeof frame.sig === "string" &&
        frame.sig !== ""
      ) {
        sendJson(pending.ws, {
          t: "pair.paired",
          ct: frame.ct,
          sig: frame.sig,
        });
        closeSocket(pending.ws, 1000, "paired");
      } else {
        sendJson(pending.ws, { t: "pair.reject" });
        closeSocket(pending.ws, 4001, "unauthorized");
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
      if (peer.acceptTimer !== undefined) {
        clearTimeout(peer.acceptTimer);
        peer.acceptTimer = undefined;
      }
      if (frame.t === "peer.accept") {
        peer.accepted = true;
        sendJson(peer.ws, { t: "peer.accepted" });
        const queued = peer.pending.splice(0);
        for (const signal of queued) {
          sendJson(host.ws, { t: "signal", peer: peer.id, signal });
        }
      } else {
        host.peers.delete(peerId);
        if (frame.t === "peer.retry") {
          sendJson(peer.ws, { t: "peer.retry" });
          closeSocket(peer.ws, 1011, "retry");
        } else {
          sendJson(peer.ws, { t: "peer.rejected" });
          closeSocket(peer.ws, 4001, "unauthorized");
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
      if (peer.acceptTimer !== undefined) {
        clearTimeout(peer.acceptTimer);
        peer.acceptTimer = undefined;
      }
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
      closeSocket(peer.ws, code, reason);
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
