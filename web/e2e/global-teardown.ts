import { readFileSync, rmSync } from "node:fs";
import { statePath } from "./global-setup.ts";
import { stopProcessGroup } from "./support/stopgroup.ts";

export default async function globalTeardown(): Promise<void> {
  const state = JSON.parse(readFileSync(statePath, "utf8")) as {
    pid: number;
    home: string;
  };
  await stopProcessGroup(state.pid);
  rmSync(state.home, { recursive: true, force: true });
  rmSync(statePath, { force: true });
}
