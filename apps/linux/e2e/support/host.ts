/**
 * Plan 0072 W1.5: one disposable `sevn serve` host for the Linux app smoke test. It accepts the
 * app's webview origin (`tauri://localhost`, W0.2 / D4) through `http.allowed_origins`, and
 * the name the app dials through `http.allowed_hosts`.
 */
import { type ChildProcess, execFileSync, spawn } from "node:child_process";
import {
  accessSync,
  constants,
  existsSync,
  mkdirSync,
  rmSync,
  writeFileSync,
} from "node:fs";
import { createServer } from "node:net";
import { tmpdir } from "node:os";
import path from "node:path";

export const APP_ORIGIN = "tauri://localhost";
/**
 * Resolves to loopback, but the host does not treat it as a local login: over
 * `ws://127.0.0.1` no device pairing would happen.
 */
export const HOST_NAME = "sevn.localhost";
const CROCKFORD_CODE = /\b[0-9A-HJKMNP-TV-Z]{8}\b/;
export const repo = path.resolve(import.meta.dirname, "../../../..");

export type Host = {
  home: string;
  port: number;
  base: string;
  child: ChildProcess;
};

function freePort(): Promise<number> {
  return new Promise((resolve, reject) => {
    const server = createServer();
    server.on("error", reject);
    server.listen(0, "127.0.0.1", () => {
      const address = server.address();
      if (address === null || typeof address === "string") {
        reject(new Error("no port"));
        return;
      }
      const { port } = address;
      server.close(() => resolve(port));
    });
  });
}

function env(home: string): NodeJS.ProcessEnv {
  return {
    ...process.env,
    SEVN_HOME: home,
    SEVN_WEB_DIST: path.join(repo, "web", "dist"),
    SEVN_SECRETS__BACKEND: "age-file",
    SEVN_DEV: "1",
    SEVN_TEST_MODEL: "echo",
    SEVN_WORKSPACES: path.join(home, "workspaces"),
  };
}

/** tmpfs when there is one: a slow disk stalled a host's first migrations (WV). */
function scratchRoot(): string {
  try {
    accessSync("/dev/shm", constants.W_OK);
    return "/dev/shm";
  } catch {
    return tmpdir();
  }
}

export async function startHost(tag: string): Promise<Host> {
  const home = path.join(scratchRoot(), `sevn-0072-${tag}-${process.pid}`);
  rmSync(home, { recursive: true, force: true });
  mkdirSync(home, { recursive: true });
  const port = await freePort();
  writeFileSync(
    path.join(home, "config.toml"),
    `[secrets]\nbackend = "age-file"\n\n[http]\nport = ${port}\nallowed_origins = ["${APP_ORIGIN}"]\nallowed_hosts = ["127.0.0.1:${port}", "${HOST_NAME}:${port}"]\n`,
    "utf8",
  );
  const child = spawn(
    "uv",
    [
      "run",
      "python",
      "apps/linux/e2e/support/serve_seeded.py",
      "serve",
      "--home",
      home,
      "--host",
      "127.0.0.1",
      "--port",
      String(port),
    ],
    { cwd: repo, detached: true, stdio: "ignore", env: env(home) },
  );
  child.unref();
  const host = { home, port, base: `http://127.0.0.1:${port}`, child };
  const tokenFile = path.join(home, "run", "token");
  for (let attempt = 0; attempt < 300; attempt += 1) {
    if (child.exitCode !== null) break;
    if (existsSync(tokenFile)) {
      try {
        const response = await fetch(`${host.base}/health`, {
          signal: AbortSignal.timeout(500),
        });
        if (response.ok) return host;
      } catch {
        // Still starting.
      }
    }
    await new Promise((resolve) => setTimeout(resolve, 100));
  }
  stopHost(host);
  throw new Error(`sevn serve did not become healthy on ${host.base}`);
}

export function stopHost(host: Host | undefined): void {
  if (host === undefined) return;
  try {
    if (host.child.pid !== undefined) process.kill(-host.child.pid, "SIGTERM");
  } catch {
    // Already gone.
  }
  rmSync(host.home, {
    recursive: true,
    force: true,
    maxRetries: 5,
    retryDelay: 100,
  });
}

export function sevn(host: Host, args: string[]): string {
  return execFileSync("uv", ["run", "sevn", ...args, "--home", host.home], {
    cwd: repo,
    env: env(host.home),
    encoding: "utf8",
  });
}

/** An owner ticket's short code: only an owner profile may approve from a notification (D5). */
export function ownerShortCode(host: Host): string {
  const minted = sevn(host, ["pair", "--scope", "owner"]);
  const code = CROCKFORD_CODE.exec(
    minted
      .split("\n")
      .filter((line) => !line.includes("sevn://"))
      .join("\n"),
  )?.[0];
  if (code === undefined) throw new Error(`no short code in:\n${minted}`);
  return code;
}

/**
 * Asks the host process to create the "Review fixture" bot with a waiting `bot.create` approval
 * for `PROPOSED_BOT` (see `serve_seeded.py`).
 */
export function requestApproval(host: Host): void {
  writeFileSync(path.join(host.home, "run", "seed-approval"), "", "utf8");
}

/** The bot the seeded approval creates once an owner approves it. */
export const PROPOSED_BOT = "Proposed child";

/** Ids of the approvals still waiting on the host. */
export function waitingPendingIds(host: Host): string[] {
  const out = sevn(host, ["probe", "call", "pending.list", "{}"]);
  const result = JSON.parse(out) as { pending?: Array<{ id: string }> };
  return (result.pending ?? []).map((item) => item.id);
}

/** One approval as the host stored it: `resolved` alone does not say approved or denied. */
export function storedApproval(
  host: Host,
  id: string,
): { status: string; decision: string | null } {
  const script = [
    "import json, sqlite3, sys",
    "db = sqlite3.connect(sys.argv[1])",
    "row = db.execute('select status, answer from pending_requests where id = ?', sys.argv[2:]).fetchone()",
    "print(json.dumps({'status': row[0], 'decision': json.loads(row[1] or '{}').get('decision')}))",
  ].join("\n");
  const out = execFileSync(
    "uv",
    ["run", "python", "-c", script, path.join(host.home, "sevn.db"), id],
    { cwd: repo, encoding: "utf8", env: env(host.home) },
  );
  return JSON.parse(out) as { status: string; decision: string | null };
}

export function botNames(host: Host): string[] {
  const out = sevn(host, ["probe", "call", "bots.list", "{}"]);
  const result = JSON.parse(out) as { bots?: Array<{ name: string }> };
  return (result.bots ?? []).map((bot) => bot.name);
}
