// @vitest-environment node
import { type ChildProcess, spawn } from "node:child_process";
import { existsSync, mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { afterEach, describe, expect, test } from "vitest";
import { stopProcessGroup } from "../../e2e/support/stopgroup.ts";

/** Starts a detached group: a leader that exits on SIGTERM and a child that runs `onTerm`. */
async function startGroup(
  onTerm: string,
): Promise<{ home: string; leader: ChildProcess; pid: number }> {
  const home = mkdtempSync(path.join(tmpdir(), "sevn-stopgroup-"));
  const worker = `
    const fs = require("node:fs");
    const home = process.argv[1];
    process.on("SIGTERM", () => { ${onTerm} });
    setInterval(() => {}, 1000);
    fs.writeFileSync(home + "/ready", "");
  `;
  const leaderCode = `
    require("node:child_process").spawn(process.execPath, ["-e", ${JSON.stringify(worker)}, process.argv[1]], { stdio: "ignore" });
    process.on("SIGTERM", () => process.exit(0));
    setInterval(() => {}, 1000);
  `;
  const leader = spawn(process.execPath, ["-e", leaderCode, home], {
    detached: true,
    stdio: "ignore",
  });
  if (leader.pid === undefined) throw new Error("leader did not start");
  for (let i = 0; i < 200 && !existsSync(path.join(home, "ready")); i += 1) {
    await new Promise((resolve) => setTimeout(resolve, 25));
  }
  expect(existsSync(path.join(home, "ready"))).toBe(true);
  return { home, leader, pid: leader.pid };
}

function groupAlive(pid: number): boolean {
  try {
    process.kill(-pid, 0);
    return true;
  } catch {
    return false;
  }
}

describe("stopProcessGroup", () => {
  let started: { home: string; pid: number } | undefined;

  afterEach(() => {
    if (started === undefined) return;
    if (groupAlive(started.pid)) process.kill(-started.pid, "SIGKILL");
    rmSync(started.home, { recursive: true, force: true });
    started = undefined;
  });

  test("waits for a member that outlives the leader and still writes", async () => {
    started = await startGroup(`
      setTimeout(() => { fs.writeFileSync(home + "/late", ""); process.exit(0); }, 600);
    `);
    await stopProcessGroup(started.pid);
    expect(groupAlive(started.pid)).toBe(false);
    expect(existsSync(path.join(started.home, "late"))).toBe(true);
  });

  test("kills a member that ignores SIGTERM", async () => {
    started = await startGroup("");
    await stopProcessGroup(started.pid, 200);
    expect(groupAlive(started.pid)).toBe(false);
  });

  test("returns when the group is already gone", async () => {
    started = await startGroup("process.exit(0);");
    await stopProcessGroup(started.pid);
    await expect(stopProcessGroup(started.pid)).resolves.toBeUndefined();
  });
});
