const POLL_MS = 50;

function signalGroup(pid: number, signal: NodeJS.Signals | 0): boolean {
  try {
    process.kill(-pid, signal);
    return true;
  } catch {
    // ESRCH: the group is gone. EPERM: macOS reports a group that holds only zombies this way.
    return false;
  }
}

async function groupExits(pid: number, withinMs: number): Promise<boolean> {
  const deadline = Date.now() + withinMs;
  while (signalGroup(pid, 0)) {
    if (Date.now() >= deadline) {
      return false;
    }
    await new Promise((resolve) => setTimeout(resolve, POLL_MS));
  }
  return true;
}

/**
 * Stop a detached child's whole process group and wait until every member has exited, so nothing
 * still writes to its home when the caller deletes it. Kills the group if SIGTERM is not enough.
 */
export async function stopProcessGroup(
  pid: number,
  graceMs = 10_000,
): Promise<void> {
  signalGroup(pid, "SIGTERM");
  if (await groupExits(pid, graceMs)) {
    return;
  }
  signalGroup(pid, "SIGKILL");
  if (!(await groupExits(pid, 5_000))) {
    throw new Error(`process group ${pid} survived SIGKILL`);
  }
}
