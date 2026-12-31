/** Local Miniflare edge + local TURN server + host + separate-origin SPA for remote e2e (0080). */
import { type ChildProcess, execFileSync, spawn } from "node:child_process";
import {
  createReadStream,
  existsSync,
  mkdirSync,
  readFileSync,
  rmSync,
  statSync,
  writeFileSync,
} from "node:fs";
import { createServer as createHttpServer, type Server } from "node:http";
import { createServer as createNetServer } from "node:net";
import { tmpdir } from "node:os";
import path from "node:path";
import { build } from "esbuild";
import { Miniflare } from "miniflare";
import { type LocalTurnServer, startLocalTurnServer } from "./turn.ts";
import type { Host } from "./twohosts.ts";

const repo = path.resolve(import.meta.dirname, "../../..");
const TURN_SECRET = "test-turn-secret";
export const REMOTE_HOSTNAME = "host-c.sevn.test";

function freePort(): Promise<number> {
  return new Promise((resolve, reject) => {
    const server = createNetServer();
    server.on("error", reject);
    server.listen(0, "127.0.0.1", () => {
      const address = server.address();
      if (address === null || typeof address === "string") {
        server.close();
        reject(new Error("no port"));
        return;
      }
      const { port } = address;
      server.close(() => resolve(port));
    });
  });
}

function hostEnv(home: string): NodeJS.ProcessEnv {
  const clean = { ...process.env };
  delete clean.SEVN_ALLOWED_HOSTS;
  return {
    ...clean,
    SEVN_HOME: home,
    SEVN_SECRETS__BACKEND: "age-file",
    SEVN_DEV: "1",
    SEVN_TEST_MODEL: "echo",
    SEVN_WORKSPACES: path.join(home, "workspaces"),
  };
}

async function waitForHost(
  child: ChildProcess,
  home: string,
  port: number,
): Promise<string> {
  const tokenFile = path.join(home, "run", "token");
  for (let attempt = 0; attempt < 300; attempt += 1) {
    if (child.exitCode !== null || child.signalCode !== null) {
      throw new Error(`host exited early on ${port}`);
    }
    try {
      const response = await fetch(`http://127.0.0.1:${port}/health`, {
        signal: AbortSignal.timeout(500),
      });
      if (response.ok && existsSync(tokenFile)) {
        return readFileSync(tokenFile, "utf8").trim();
      }
    } catch {
      // still starting
    }
    await new Promise((resolve) => setTimeout(resolve, 100));
  }
  throw new Error(`host did not become healthy on ${port}`);
}

function contentTypes(file: string): string {
  if (file.endsWith(".html")) return "text/html; charset=utf-8";
  if (file.endsWith(".js")) return "text/javascript; charset=utf-8";
  if (file.endsWith(".css")) return "text/css; charset=utf-8";
  if (file.endsWith(".svg")) return "image/svg+xml";
  if (file.endsWith(".json")) return "application/json";
  if (file.endsWith(".png")) return "image/png";
  if (file.endsWith(".wasm")) return "application/wasm";
  return "application/octet-stream";
}

async function startSpa(
  dist: string,
): Promise<{ url: string; server: Server }> {
  if (!existsSync(path.join(dist, "index.html"))) {
    throw new Error("web/dist is missing; build the web app before the e2e");
  }
  const server = createHttpServer((request, response) => {
    const rawPath = decodeURIComponent(
      new URL(request.url ?? "/", "http://x").pathname,
    );
    const relative = rawPath.replace(/^\/+/, "");
    let candidate = path.resolve(dist, relative);
    if (!candidate.startsWith(path.resolve(dist))) {
      response.writeHead(404);
      response.end();
      return;
    }
    if (!existsSync(candidate) || statSync(candidate).isDirectory()) {
      candidate = path.join(dist, "index.html");
    }
    response.writeHead(200, { "content-type": contentTypes(candidate) });
    createReadStream(candidate).pipe(response);
  });
  const port = await freePort();
  await new Promise<void>((resolve) =>
    server.listen(port, "127.0.0.1", () => resolve()),
  );
  return { url: `http://127.0.0.1:${port}`, server };
}

export type RemoteStack = {
  host: Host;
  hostId: string;
  hostPubkey: string;
  edgeUrl: string;
  edgePort: number;
  spaUrl: string;
  turn: LocalTurnServer;
  stop: () => Promise<void>;
};

export async function startRemoteStack(
  tag: string,
  options: { edge?: "worker" | "selfhost" } = {},
): Promise<RemoteStack> {
  const edgeKind = options.edge ?? "worker";
  const turn = await startLocalTurnServer(TURN_SECRET);
  const edgePort = await freePort();
  let mf: Miniflare | null = null;
  let kv: KVNamespace | null = null;
  let edgeProcess: ChildProcess | null = null;
  const edgeDb = path.join(
    tmpdir(),
    `sevn-0080-edge-${tag}-${process.pid}.sqlite`,
  );
  rmSync(edgeDb, { recursive: true, force: true });
  const edgeEnv = {
    ...process.env,
    SEVN_EDGE_DB: edgeDb,
    TURN_SECRET,
    TURN_URLS: `turn:127.0.0.1:${turn.port}?transport=udp`,
  };
  if (edgeKind === "worker") {
    const script = await build({
      entryPoints: [path.join(repo, "edge", "src", "index.ts")],
      bundle: true,
      format: "esm",
      target: "es2022",
      write: false,
      logLevel: "silent",
    });
    const workerSource = script.outputFiles[0]?.text ?? "";
    mf = new Miniflare({
      modules: true,
      script: workerSource,
      host: "127.0.0.1",
      port: edgePort,
      compatibilityDate: "2026-08-06",
      kvNamespaces: ["SEVN_HOSTS"],
      durableObjects: { HOST_DO: { className: "HostDO", useSQLite: true } },
      bindings: {
        TURN_SECRET,
        TURN_URLS: `turn:127.0.0.1:${turn.port}?transport=udp`,
        APNS_BASE_URL: "https://api.push.apple.com",
      },
    });
    await mf.ready;
    kv = (await mf.getKVNamespace("SEVN_HOSTS")) as unknown as KVNamespace;
  } else {
    const python = path.join(repo, "edge", "selfhost", "app");
    edgeProcess = spawn(
      "uv",
      [
        "run",
        "python",
        "-c",
        `import sys; sys.path.insert(0, ${JSON.stringify(python)}); import uvicorn; from main import create_app; uvicorn.run(create_app(), host="127.0.0.1", port=${edgePort}, log_level="error", ws="websockets", ws_max_size=65536, proxy_headers=False)`,
      ],
      { cwd: repo, detached: true, stdio: "ignore", env: edgeEnv },
    );
    edgeProcess.unref();
    let ready = false;
    for (let attempt = 0; attempt < 200; attempt += 1) {
      try {
        const response = await fetch(`http://127.0.0.1:${edgePort}/health`, {
          signal: AbortSignal.timeout(300),
        });
        if (response.ok) {
          ready = true;
          break;
        }
      } catch {
        // still starting
      }
      await new Promise((resolve) => setTimeout(resolve, 100));
    }
    if (!ready) {
      throw new Error("selfhost edge did not become healthy");
    }
  }
  const dist = path.join(repo, "web", "dist");
  const spa = await startSpa(dist);
  const hostPort = await freePort();
  const home = path.join(tmpdir(), `sevn-0080-${tag}-${process.pid}`);
  rmSync(home, { recursive: true, force: true });
  mkdirSync(home, { recursive: true });
  const edgeUrl = `http://127.0.0.1:${edgePort}`;
  writeFileSync(
    path.join(home, "config.toml"),
    edgeKind === "selfhost"
      ? `[secrets]\nbackend = "age-file"\n\n[http]\nport = ${hostPort}\n\n[edge]\nurl = "${edgeUrl}"\n`
      : `[secrets]\nbackend = "age-file"\n\n[http]\nport = ${hostPort}\n` +
          `allowed_hosts = ["${REMOTE_HOSTNAME}:${hostPort}"]\n` +
          `allowed_origins = ["${spa.url}"]\n\n[edge]\nurl = "${edgeUrl}"\n`,
    "utf8",
  );
  const env = {
    ...hostEnv(home),
    SEVN_LINK__BINARY: path.join(repo, "link", "target", "debug", "sevn-link"),
  };
  const identity = JSON.parse(
    execFileSync(
      "uv",
      [
        "run",
        "python",
        "-c",
        "import base64, json; from sevn.config import Settings; from sevn.paths import Paths;" +
          " from sevn.identity import load_or_create; from sevn.secrets.backends import open_backend;" +
          " i = load_or_create(open_backend(Settings.load(), Paths.from_env()));" +
          " print(json.dumps({'host_id': i.host_id," +
          " 'pubkey': base64.urlsafe_b64encode(i.public_key).decode().rstrip('=')}))",
      ],
      { cwd: repo, env, encoding: "utf8" },
    ),
  ) as { host_id: string; pubkey: string };
  if (kv !== null) {
    await kv.put(identity.host_id, identity.pubkey);
  } else {
    execFileSync(
      "uv",
      [
        "run",
        "python",
        "-c",
        "import sys; sys.path.insert(0, sys.argv[1]); from store import HostStore; HostStore(sys.argv[2]).put(sys.argv[3], sys.argv[4])",
        path.join(repo, "edge", "selfhost", "app"),
        edgeDb,
        identity.host_id,
        identity.pubkey,
      ],
      { cwd: repo, env: edgeEnv, encoding: "utf8" },
    );
  }
  const hostProcessEnv = env;
  const child = spawn(
    "uv",
    [
      "run",
      "sevn",
      "serve",
      "--home",
      home,
      "--host",
      "127.0.0.1",
      "--port",
      String(hostPort),
    ],
    { cwd: repo, detached: true, stdio: "ignore", env: hostProcessEnv },
  );
  child.unref();
  const host: Host = {
    home,
    port: hostPort,
    base: `http://127.0.0.1:${hostPort}`,
    token: "",
    child,
  };
  try {
    host.token = await waitForHost(child, home, hostPort);
  } catch (error) {
    try {
      if (child.pid !== undefined) process.kill(-child.pid, "SIGTERM");
    } catch {
      // already gone
    }
    rmSync(home, { recursive: true, force: true });
    if (edgeProcess?.pid !== undefined) {
      try {
        process.kill(-edgeProcess.pid, "SIGTERM");
      } catch {
        // already gone
      }
    }
    rmSync(edgeDb, { force: true });
    await mf?.dispose();
    await turn.close();
    await new Promise<void>((resolve) => spa.server.close(() => resolve()));
    throw error;
  }
  return {
    host,
    hostId: identity.host_id,
    hostPubkey: identity.pubkey,
    edgeUrl,
    edgePort,
    spaUrl: spa.url,
    turn,
    stop: async () => {
      try {
        if (host.child.pid !== undefined) {
          process.kill(-host.child.pid, "SIGTERM");
        }
      } catch {
        // already gone
      }
      rmSync(home, {
        recursive: true,
        force: true,
        maxRetries: 5,
        retryDelay: 100,
      });
      if (edgeProcess?.pid !== undefined) {
        try {
          process.kill(-edgeProcess.pid, "SIGTERM");
        } catch {
          // already gone
        }
      }
      rmSync(edgeDb, { force: true });
      await mf?.dispose();
      await turn.close();
      await new Promise<void>((resolve) => spa.server.close(() => resolve()));
    },
  };
}
