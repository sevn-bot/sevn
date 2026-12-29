/**
 * Shared smoke for the Cloudflare Worker and the self-hosted edge (plan 0080 W5).
 *
 * Usage: tsx edge/scripts/smoke.ts <http(s)://edge> --host-id <id> --host-seed <64 hex>
 * The host's Ed25519 public key must already be registered at the edge (KV / SQLite).
 */
import {
  createHash,
  createPrivateKey,
  createPublicKey,
  randomBytes,
  sign,
} from "node:crypto";

const PREFIX = Buffer.from("302e020100300506032b657004220420", "hex");

function b64u(bytes: Uint8Array | Buffer): string {
  return Buffer.from(bytes)
    .toString("base64")
    .replaceAll("+", "-")
    .replaceAll("/", "_")
    .replace(/=+$/, "");
}

function sha256Hex(text: string | Uint8Array): string {
  return createHash("sha256").update(text).digest("hex");
}

function parseArgs(argv: string[]): {
  baseUrl: string;
  hostId: string;
  seedHex: string;
} {
  const baseUrl = argv.find((item) => !item.startsWith("--"));
  const value = (name: string): string => {
    const index = argv.indexOf(name);
    return index >= 0 ? (argv[index + 1] ?? "") : "";
  };
  const hostId = value("--host-id");
  let seedHex = value("--host-seed");
  if (seedHex === "") {
    // Ephemeral seed for a self-hosted run; register the derived public key at the edge.
    seedHex = randomBytes(32).toString("hex");
  }
  if (!baseUrl || !hostId) {
    throw new Error(
      "usage: smoke.ts <http(s)://edge> --host-id <id> [--host-seed <64 hex>]",
    );
  }
  return { baseUrl: baseUrl.replace(/\/+$/, ""), hostId, seedHex };
}

type Frame = Record<string, unknown>;

class WsClient {
  private readonly ws: WebSocket;
  private readonly frames: Frame[] = [];

  constructor(url: string) {
    this.ws = new WebSocket(url);
    this.ws.addEventListener("message", (event) => {
      try {
        const parsed = JSON.parse(String(event.data)) as unknown;
        if (typeof parsed === "object" && parsed !== null) {
          this.frames.push(parsed as Frame);
        }
      } catch {
        // ignore
      }
    });
  }

  open(timeoutMs = 5000): Promise<void> {
    if (this.ws.readyState === 1) {
      return Promise.resolve();
    }
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        reject(new Error("websocket open timeout"));
      }, timeoutMs);
      this.ws.addEventListener("open", () => {
        clearTimeout(timer);
        resolve();
      });
      this.ws.addEventListener("error", () => {
        clearTimeout(timer);
        reject(new Error("websocket error"));
      });
    });
  }

  send(value: Frame): void {
    this.ws.send(JSON.stringify(value));
  }

  async waitFor(
    predicate: (frame: Frame) => boolean,
    timeoutMs = 4000,
  ): Promise<Frame> {
    const started = Date.now();
    for (;;) {
      const found = this.frames.find(predicate);
      if (found !== undefined) {
        return found;
      }
      if (Date.now() - started > timeoutMs) {
        throw new Error(
          `frame not received; got ${JSON.stringify(this.frames)}`,
        );
      }
      await new Promise((resolve) => setTimeout(resolve, 10));
    }
  }

  close(): void {
    try {
      this.ws.close();
    } catch {
      // already closed
    }
  }
}

async function main(): Promise<void> {
  const { baseUrl, hostId, seedHex } = parseArgs(process.argv.slice(2));
  const privateKey = createPrivateKey({
    key: Buffer.concat([PREFIX, Buffer.from(seedHex, "hex")]),
    format: "der",
    type: "pkcs8",
  });
  const publicKey = createPublicKey(privateKey)
    .export({ format: "der", type: "spki" })
    .subarray(-32);
  const devicePrivateKey = createPrivateKey({
    key: Buffer.concat([PREFIX, randomBytes(32)]),
    format: "der",
    type: "pkcs8",
  });
  const signWith = (
    key: ReturnType<typeof createPrivateKey>,
    message: string | Uint8Array,
  ): string =>
    b64u(
      sign(
        null,
        typeof message === "string" ? Buffer.from(message) : message,
        key,
      ),
    );
  const signB64 = (message: string | Uint8Array): string =>
    signWith(privateKey, message);
  const signDevice = (message: string | Uint8Array): string =>
    signWith(devicePrivateKey, message);
  const wsBase = baseUrl.replace(/^https:/, "wss:").replace(/^http:/, "ws:");
  const now = (): number => Math.floor(Date.now() / 1000);

  const health = await fetch(`${baseUrl}/health`);
  if (health.status !== 200) {
    throw new Error(`health failed: ${health.status}`);
  }

  const hostUrl = `${wsBase}/v1/host/${hostId}`;
  const host = new WsClient(hostUrl);
  await host.open();
  const hostTs = now();
  host.send({
    t: "hello",
    host_id: hostId,
    ts: hostTs,
    sig: signB64(`sevn-v1|edge|${hostId}${hostTs}`),
  });
  await host.waitFor((frame) => frame.t === "hello.ok");
  process.stdout.write(`host hello ok (pubkey ${b64u(publicKey)})\n`);

  const peer = new WsClient(`${wsBase}/v1/peer/${hostId}`);
  await peer.open();
  const peerTs = now();
  const peerNonce = b64u(randomBytes(16));
  peer.send({
    t: "hello",
    device_id: "dev_smoke",
    ts: peerTs,
    nonce: peerNonce,
    sig: signDevice(`sevn-v1|peer|${hostId}dev_smoke${peerTs}|${peerNonce}`),
  });
  const hello = await host.waitFor((frame) => frame.t === "peer.hello");
  const peerId = String(hello.peer);
  host.send({ t: "peer.accept", peer: peerId });
  peer.send({ type: "offer", sdp: "v=0 smoke-offer" });
  const offer = await host.waitFor(
    (frame) =>
      frame.t === "signal" &&
      (frame.signal as Frame | undefined)?.type === "offer",
  );
  host.send({
    t: "signal",
    peer: peerId,
    signal: { type: "answer", sdp: "v=0 smoke-answer" },
  });
  const answer = await peer.waitFor((frame) => frame.type === "answer");
  if (offer.peer !== peerId || answer.sdp !== "v=0 smoke-answer") {
    throw new Error("peer signalling failed");
  }
  process.stdout.write("peer relay ok\n");

  const refused = await fetch(`${baseUrl}/v1/turn`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ host_id: hostId, device_id: "dev_unknown" }),
  });
  if (refused.status !== 403) {
    throw new Error(`unknown peer TURN not refused: ${refused.status}`);
  }
  const turnResponse = await fetch(`${baseUrl}/v1/turn`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ host_id: hostId, device_id: "dev_smoke" }),
  });
  if (turnResponse.status !== 200) {
    throw new Error(`TURN failed: ${turnResponse.status}`);
  }
  const turn = (await turnResponse.json()) as {
    username?: string;
    credential?: string;
    urls?: string[];
  };
  if (
    !String(turn.username).endsWith(`:${hostId}:dev_smoke`) ||
    !turn.credential ||
    !turn.urls?.some((url) => url.startsWith("turn:"))
  ) {
    throw new Error("TURN credentials malformed");
  }
  process.stdout.write("turn ok\n");

  const rawHook = new TextEncoder().encode('{"smoke":"hook"}');
  const hookPromise = fetch(`${baseUrl}/v1/hooks/${hostId}/route_smoke`, {
    method: "POST",
    headers: {
      "X-Sevn-Delivery": "delivery-smoke",
      "X-Sevn-Signature": `sha256=${"a".repeat(64)}`,
    },
    body: rawHook,
  });
  const hook = await host.waitFor((frame) => frame.t === "hook");
  if (hook.route_id !== "route_smoke" || hook.headers === undefined) {
    throw new Error("hook frame malformed");
  }
  if (
    Buffer.from(String(hook.body), "base64").toString("utf8") !==
    '{"smoke":"hook"}'
  ) {
    throw new Error("hook body differs");
  }
  host.send({
    t: "hook.response",
    id: hook.id,
    status: 202,
    body: '{"job_id":"job_smoke"}',
  });
  const hookResponse = await hookPromise;
  if (hookResponse.status !== 202) {
    throw new Error(`hook status ${hookResponse.status}`);
  }
  process.stdout.write("hooks ok\n");

  const presencePromise = fetch(
    `${baseUrl}/v1/presence/${hostId}?device=dev_smoke&ts=${now()}&nonce=${b64u(randomBytes(16))}&sig=rnln`,
  );
  const presenceQuery = await host.waitFor(
    (frame) => frame.t === "presence.query",
  );
  if (presenceQuery.device_id !== "dev_smoke") {
    throw new Error("presence query malformed");
  }
  host.send({ t: "presence.result", id: presenceQuery.id, online: true });
  const presenceResponse = await presencePromise;
  const presence = (await presenceResponse.json()) as { online?: boolean };
  if (presenceResponse.status !== 200 || presence.online !== true) {
    throw new Error("presence failed");
  }
  process.stdout.write("presence ok\n");

  const pushBody = JSON.stringify({
    device_id: "dev_smoke",
    token: "apns-token",
    envelope: {
      v: 1,
      kid: "dev_smoke",
      ts: 1800000000,
      exp: 1800003600,
      n: b64u(new Uint8Array(24)),
      ct: b64u(new Uint8Array(32)),
    },
  });
  const pushTs = now();
  const pushResponse = await fetch(`${baseUrl}/v1/push`, {
    method: "POST",
    headers: {
      "X-Sevn-Host": hostId,
      "X-Sevn-Ts": String(pushTs),
      "X-Sevn-Sig": signB64(
        `sevn-v1|push|${hostId}${pushTs}${sha256Hex(pushBody)}`,
      ),
    },
    body: pushBody,
  });
  if (pushResponse.status !== 202) {
    throw new Error(`push failed: ${pushResponse.status}`);
  }
  process.stdout.write("push ok\n");

  host.close();
  peer.close();
  process.stdout.write("smoke ok\n");
}

main().catch((error: unknown) => {
  process.stderr.write(`smoke failed: ${String(error)}\n`);
  process.exit(1);
});
