import { useEffect, useRef, useState } from "react";
import { NativeError } from "../../client/errors.ts";
import {
  type PlatformPortals,
  type PortalStatus,
  platform,
} from "../../client/platform.ts";

type Portal = keyof PortalStatus;

const NAMES: Array<[Portal, string]> = [
  ["screenshot", "Screenshot"],
  ["screencast", "Screen cast"],
  ["file_chooser", "File chooser"],
  ["camera", "Camera"],
  ["location", "Location"],
  ["global_shortcuts", "Global shortcuts"],
];

type Outcome = { ok: boolean; text: string };

function failure(caught: unknown): Outcome {
  if (caught instanceof NativeError) {
    return { ok: false, text: `${caught.code}: ${caught.message}` };
  }
  return {
    ok: false,
    text: caught instanceof Error ? caught.message : String(caught),
  };
}

const RETRY_STOP_MS = [100, 250, 500, 1000];
const inFlightStops = new WeakMap<
  PlatformPortals,
  Map<string, Promise<void>>
>();
const failedStops = new WeakMap<PlatformPortals, Set<string>>();

/**
 * Stops a cast once, sharing an in-flight stop and retrying a transient portal failure
 * (plan 0072 F10). Failed ids stay recorded so a later mount can retry them.
 */
async function stopCast(
  portals: PlatformPortals,
  sessionId: string,
): Promise<void> {
  let pending = inFlightStops.get(portals);
  if (pending === undefined) {
    pending = new Map();
    inFlightStops.set(portals, pending);
  }
  const existing = pending.get(sessionId);
  if (existing !== undefined) {
    return existing;
  }
  const run = (async () => {
    let last: unknown;
    for (let attempt = 0; attempt <= RETRY_STOP_MS.length; attempt += 1) {
      try {
        await portals.screencastStop(sessionId);
        failedStops.get(portals)?.delete(sessionId);
        return;
      } catch (error) {
        last = error;
        if (attempt === RETRY_STOP_MS.length) {
          break;
        }
        await new Promise((resolve) =>
          setTimeout(resolve, RETRY_STOP_MS[attempt]),
        );
      }
    }
    let failed = failedStops.get(portals);
    if (failed === undefined) {
      failed = new Set();
      failedStops.set(portals, failed);
    }
    failed.add(sessionId);
    throw last;
  })();
  pending.set(sessionId, run);
  try {
    await run;
  } finally {
    pending.delete(sessionId);
  }
}

/** What each "Try" button runs; the result is shown as text. */
function trials(
  portals: PlatformPortals,
  cast: string | null,
  setCast: (id: string | null) => void,
  castRef: { current: string | null },
  alive: { current: boolean },
): Partial<Record<Portal, () => Promise<string>>> {
  return {
    screenshot: () => portals.screenshot(),
    screencast: async () => {
      if (cast !== null) {
        await stopCast(portals, cast);
        castRef.current = null;
        setCast(null);
        return `stopped ${cast}`;
      }
      const session = await portals.screencastStart(["monitor"], false);
      if (!alive.current) {
        // The card went away while the portal was picking sources (plan 0072 F10).
        await stopCast(portals, session.session_id).catch(() => undefined);
        return `stopped ${session.session_id}`;
      }
      castRef.current = session.session_id;
      setCast(session.session_id);
      return `PipeWire node ${session.node_id} (${session.session_id})`;
    },
    file_chooser: async () => (await portals.fileChoose(true, [])).join("\n"),
    camera: async () => `PipeWire node ${await portals.cameraOpen()}`,
    location: async () => {
      const fix = await portals.locationGet("coarse");
      return `${fix.latitude}, ${fix.longitude} (±${fix.accuracy} m)`;
    },
  };
}

/**
 * Settings → Device debug card for the Linux app's desktop portals (plan 0072 D6): which
 * portals this desktop offers, and a button to try each one. A browser renders nothing.
 */
export function PortalsCard() {
  const { portals } = platform();
  const [status, setStatus] = useState<PortalStatus | null>(null);
  const [statusError, setStatusError] = useState("");
  const [outcomes, setOutcomes] = useState<Partial<Record<Portal, Outcome>>>(
    {},
  );
  const [busy, setBusy] = useState<Portal | null>(null);
  const [cast, setCast] = useState<string | null>(null);
  // Leaving the card stops a running cast: nothing else could stop it (plan 0072 F10).
  const castRef = useRef<string | null>(null);
  const alive = useRef(true);
  useEffect(() => {
    alive.current = true;
    if (portals !== undefined) {
      for (const failed of failedStops.get(portals) ?? []) {
        void stopCast(portals, failed).catch(() => undefined);
      }
    }
    return () => {
      alive.current = false;
      const running = castRef.current;
      if (portals !== undefined && running !== null) {
        void stopCast(portals, running).catch(() => undefined);
      }
    };
  }, [portals]);

  useEffect(() => {
    let alive = true;
    portals?.status().then(
      (value) => {
        if (alive) setStatus(value);
      },
      (caught: unknown) => {
        if (alive) setStatusError(failure(caught).text);
      },
    );
    return () => {
      alive = false;
    };
  }, [portals]);

  if (portals === undefined) {
    return null;
  }
  const runs = trials(portals, cast, setCast, castRef, alive);

  async function attempt(portal: Portal): Promise<void> {
    const run = runs[portal];
    if (run === undefined) return;
    setBusy(portal);
    let outcome: Outcome;
    try {
      outcome = { ok: true, text: await run() };
    } catch (caught) {
      outcome = failure(caught);
    }
    if (!alive.current) {
      return;
    }
    setOutcomes((old) => ({ ...old, [portal]: outcome }));
    setBusy(null);
  }

  return (
    <section className="space-y-3 rounded border border-zinc-800 p-3">
      <h2 className="font-medium">Desktop portals</h2>
      {statusError === "" ? null : (
        <p role="alert" className="text-sm text-red-300">
          {statusError}
        </p>
      )}
      <ul className="space-y-2 text-sm">
        {NAMES.map(([portal, name]) => {
          const outcome = outcomes[portal];
          const available = status?.[portal];
          return (
            <li key={portal} className="space-y-1">
              <div className="flex items-center gap-2">
                <span className="flex-1">{name}</span>
                <span className="text-zinc-400">
                  {available === undefined
                    ? "…"
                    : available
                      ? "available"
                      : "unavailable"}
                </span>
                {runs[portal] === undefined ? null : (
                  <button
                    type="button"
                    className="rounded border border-zinc-700 px-2 py-0.5"
                    disabled={busy !== null}
                    onClick={() => {
                      void attempt(portal);
                    }}
                  >
                    {portal === "screencast" && cast !== null ? "Stop" : "Try"}
                  </button>
                )}
              </div>
              {outcome === undefined ? null : (
                <pre
                  className={`overflow-x-auto whitespace-pre-wrap rounded bg-zinc-900 px-2 py-1 ${
                    outcome.ok ? "text-zinc-100" : "text-red-300"
                  }`}
                >
                  {outcome.text}
                </pre>
              )}
            </li>
          );
        })}
      </ul>
    </section>
  );
}
