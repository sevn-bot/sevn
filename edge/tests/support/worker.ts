/** Miniflare harness for the Cloudflare edge tests (plan 0080 W1.3). */
import { build } from "esbuild";
import { Miniflare } from "miniflare";

export type KeyPair = {
  publicKey: CryptoKey;
  privateKey: CryptoKey;
  pubkey: string;
  seed: Uint8Array;
};

export function b64u(bytes: Uint8Array): string {
  let text = "";
  for (const byte of bytes) {
    text += String.fromCharCode(byte);
  }
  return btoa(text)
    .replaceAll("+", "-")
    .replaceAll("/", "_")
    .replace(/=+$/, "");
}

export function unb64u(text: string): Uint8Array {
  const padded = text.replaceAll("-", "+").replaceAll("_", "/");
  const raw = atob(padded + "=".repeat((4 - (padded.length % 4)) % 4));
  return Uint8Array.from(raw, (char) => char.charCodeAt(0));
}

export function hex(bytes: Uint8Array): string {
  return Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join(
    "",
  );
}

export async function sha256(bytes: Uint8Array): Promise<Uint8Array> {
  return new Uint8Array(
    await crypto.subtle.digest("SHA-256", Uint8Array.from(bytes)),
  );
}

export async function newEd25519(): Promise<KeyPair> {
  const pair = (await crypto.subtle.generateKey({ name: "Ed25519" }, true, [
    "sign",
    "verify",
  ])) as CryptoKeyPair;
  const raw = new Uint8Array(
    await crypto.subtle.exportKey("raw", pair.publicKey),
  );
  const jwk = await crypto.subtle.exportKey("jwk", pair.privateKey);
  const seed = unb64u(jwk.d ?? "");
  return { ...pair, pubkey: b64u(raw), seed };
}

export async function signEd25519(
  privateKey: CryptoKey,
  message: Uint8Array,
): Promise<string> {
  const sig = await crypto.subtle.sign(
    { name: "Ed25519" },
    privateKey,
    Uint8Array.from(message),
  );
  return b64u(new Uint8Array(sig));
}

export function text(value: string): Uint8Array {
  return new TextEncoder().encode(value);
}

export function hostHelloMessage(hostId: string, ts: number): Uint8Array {
  return text(`sevn-v1|edge|${hostId}${ts}`);
}

export function pushMessage(
  hostId: string,
  ts: number,
  body: Uint8Array,
): Promise<Uint8Array> {
  return sha256(body).then((digest) =>
    text(`sevn-v1|push|${hostId}${ts}${hex(digest)}`),
  );
}

export function signalMessage(
  type: "turn" | "presence",
  parts: (string | number)[],
): Uint8Array {
  return text(`sevn-v1|${type}|${parts.join("")}`);
}

type StdioStream = {
  on(event: "data", listener: (chunk: { toString(): string }) => void): void;
};

export type EdgeEnv = {
  mf: Miniflare;
  kv: KVNamespace;
  logs: () => string;
  close: () => Promise<void>;
};

export async function createEdgeEnv(
  bindings: Record<string, string> = {},
): Promise<EdgeEnv> {
  const built = await build({
    entryPoints: [new URL("../../src/index.ts", import.meta.url).pathname],
    bundle: true,
    format: "esm",
    target: "es2022",
    write: false,
    logLevel: "silent",
  });
  const script = built.outputFiles[0]?.text ?? "";
  let logs = "";
  const mf = new Miniflare({
    name: "sevn-edge",
    modules: true,
    script,
    compatibilityDate: "2026-08-06",
    kvNamespaces: ["SEVN_HOSTS"],
    durableObjects: {
      HOST_DO: { className: "HostDO", useSQLite: true },
    },
    bindings: {
      TURN_SECRET: "test-turn-secret",
      TURN_URLS:
        "turn:turn.example:3478?transport=udp,turn:turn.example:3478?transport=tcp,turns:turn.example:443?transport=tcp",
      APNS_BASE_URL: "https://api.push.apple.com",
      ...bindings,
    },
    handleRuntimeStdio(stdout: StdioStream, stderr: StdioStream) {
      stdout.on("data", (chunk) => {
        logs += chunk.toString();
      });
      stderr.on("data", (chunk) => {
        logs += chunk.toString();
      });
    },
  });
  await mf.ready;
  const kv = (await mf.getKVNamespace("SEVN_HOSTS")) as unknown as KVNamespace;
  return {
    mf,
    kv,
    logs: () => logs,
    close: () => mf.dispose(),
  };
}

type RawSocket = {
  accept(): void;
  addEventListener(
    type: string,
    listener: (event: {
      data?: unknown;
      code?: number;
      reason?: string;
    }) => void,
  ): void;
  send(data: unknown): void;
  close(code?: number, reason?: string): void;
};

export type Socket = {
  ws: unknown;
  messages: Record<string, unknown>[];
  send: (value: Record<string, unknown> | string) => void;
  waitFor: (
    predicate: (message: Record<string, unknown>) => boolean,
    timeoutMs?: number,
  ) => Promise<Record<string, unknown>>;
  closed: () => { code: number; reason: string } | null;
  waitClosed: (timeoutMs?: number) => Promise<{ code: number; reason: string }>;
  close: () => void;
};

export async function openSocket(
  env: EdgeEnv,
  path: string,
  headers: Record<string, string> = {},
): Promise<Socket> {
  const response = await env.mf.dispatchFetch(`http://edge.example${path}`, {
    headers: { Upgrade: "websocket", ...headers },
  });
  if (response.status !== 101) {
    throw new Error(
      `websocket upgrade failed: ${response.status} ${await response.text()}`,
    );
  }
  const rawWs = response.webSocket;
  if (rawWs === null || rawWs === undefined) {
    throw new Error("no webSocket on upgrade response");
  }
  const ws = rawWs as unknown as RawSocket;
  ws.accept();
  const messages: Record<string, unknown>[] = [];
  let closed: { code: number; reason: string } | null = null;
  ws.addEventListener("message", (event) => {
    const raw =
      typeof event.data === "string" ? event.data : String(event.data);
    try {
      const parsed = JSON.parse(raw) as unknown;
      if (typeof parsed === "object" && parsed !== null) {
        messages.push(parsed as Record<string, unknown>);
      }
    } catch {
      // non-JSON control text is ignored by the harness
    }
  });
  ws.addEventListener("close", (event) => {
    closed = {
      code: typeof event.code === "number" ? event.code : 1006,
      reason: typeof event.reason === "string" ? event.reason : "",
    };
  });
  const waitFor = async (
    predicate: (message: Record<string, unknown>) => boolean,
    timeoutMs = 3000,
  ): Promise<Record<string, unknown>> => {
    const started = Date.now();
    for (;;) {
      const found = messages.find(predicate);
      if (found !== undefined) {
        return found;
      }
      if (Date.now() - started > timeoutMs) {
        throw new Error(
          `message not received; got ${JSON.stringify(messages)}`,
        );
      }
      await new Promise((resolve) => setTimeout(resolve, 5));
    }
  };
  const waitClosed = async (
    timeoutMs = 3000,
  ): Promise<{ code: number; reason: string }> => {
    const started = Date.now();
    for (;;) {
      if (closed !== null) {
        return closed;
      }
      if (Date.now() - started > timeoutMs) {
        throw new Error("socket did not close");
      }
      await new Promise((resolve) => setTimeout(resolve, 5));
    }
  };
  return {
    ws,
    messages,
    send(value) {
      ws.send(typeof value === "string" ? value : JSON.stringify(value));
    },
    waitFor,
    closed: () => closed,
    waitClosed,
    close() {
      ws.close();
    },
  };
}

export async function sleep(ms: number): Promise<void> {
  await new Promise((resolve) => setTimeout(resolve, ms));
}

const lastHostHelloTs = new WeakMap<EdgeEnv, number>();

export async function connectHost(
  env: EdgeEnv,
  hostId: string,
  key: KeyPair,
): Promise<Socket> {
  const socket = await openSocket(env, `/v1/host/${hostId}`);
  const previous = lastHostHelloTs.get(env) ?? 0;
  const ts = Math.max(Math.floor(Date.now() / 1000), previous + 1);
  lastHostHelloTs.set(env, ts);
  socket.send({
    t: "hello",
    host_id: hostId,
    ts,
    sig: await signEd25519(key.privateKey, hostHelloMessage(hostId, ts)),
  });
  await socket.waitFor((message) => message.t === "hello.ok");
  return socket;
}

export async function connectPeer(
  env: EdgeEnv,
  hostId: string,
  deviceId: string,
  host: Socket,
): Promise<{ socket: Socket; peerId: string }> {
  const socket = await openSocket(env, `/v1/peer/${hostId}`);
  const ts = Math.floor(Date.now() / 1000);
  socket.send({
    t: "hello",
    device_id: deviceId,
    ts,
    sig: "unverified-by-edge",
  });
  const hello = await host.waitFor(
    (message) =>
      message.t === "peer.hello" &&
      (message.hello as Record<string, unknown>)?.device_id === deviceId,
  );
  const peerId = String(hello.peer);
  host.send({ t: "peer.accept", peer: peerId });
  return { socket, peerId };
}

/** Really evict the active HostDO while keeping acknowledged WebSockets hibernated. */
export async function evictHost(env: EdgeEnv): Promise<void> {
  const ids = await env.mf.listDurableObjectIds("HostDO", "sevn-edge");
  if (ids.length === 0) {
    throw new Error("HostDO instance not found to evict");
  }
  await env.mf.unsafeEvictDurableObject("sevn-edge", "HostDO", {
    id: ids[0],
    webSockets: "hibernate",
  });
}
