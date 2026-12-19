import { QueryClientProvider, useQuery } from "@tanstack/react-query";
import { useState } from "react";
import type { EvalKind, EvalRun, HostClient } from "../../client/connection.ts";
import { createQueryClient, useHostClient } from "../../client/hooks.ts";

const dayMs = 24 * 60 * 60 * 1000;
const trendDays = 30;
const pageSize = 500;

export function EvalsPanel({ botId }: { botId: string }) {
  const [client] = useState(() => createQueryClient());
  return (
    <QueryClientProvider client={client}>
      <EvalsView botId={botId} />
    </QueryClientProvider>
  );
}

function EvalsView({ botId }: { botId: string }) {
  const [now] = useState(() => Date.now());
  // Asked for separately, so frequent online runs never push offline suites out.
  const offline = useRuns(botId, "offline", now);
  const online = useRuns(botId, "online", now);

  return (
    <section className="space-y-2">
      <h2 className="text-sm font-medium">Evals</h2>
      {offline.isError || online.isError ? (
        <p role="alert">Could not load evals.</p>
      ) : offline.data && online.data ? (
        <Suites suites={bySuite([...offline.data, ...online.data])} now={now} />
      ) : (
        <p className="text-sm text-zinc-400">Loading evals…</p>
      )}
    </section>
  );
}

function useRuns(botId: string, kind: EvalKind, now: number) {
  const host = useHostClient();
  return useQuery({
    queryKey: ["evals.runs", botId, kind],
    queryFn: () => trendRuns(host, botId, kind, now - trendDays * dayMs),
  });
}

/** The newest page of runs, then older pages until one reaches back past `since`. */
async function trendRuns(
  host: HostClient,
  botId: string,
  kind: EvalKind,
  since: number,
): Promise<EvalRun[]> {
  const found: EvalRun[] = [];
  let before: string | undefined;
  while (true) {
    const { runs } = await host.call("evals.runs", {
      bot_id: botId,
      kind,
      limit: pageSize,
      ...(before === undefined ? {} : { before }),
    });
    found.push(...runs);
    const oldest = runs.at(-1);
    if (
      oldest === undefined ||
      runs.length < pageSize ||
      Date.parse(oldest.started_at) < since
    ) {
      return found;
    }
    before = oldest.id;
  }
}

function Suites({
  suites,
  now,
}: {
  suites: [string, EvalRun[]][];
  now: number;
}) {
  if (suites.length === 0) {
    return <p className="text-sm text-zinc-400">No eval runs yet</p>;
  }
  return (
    <ul className="space-y-2">
      {suites.map(([suite, runs]) => (
        <SuiteRow key={suite} suite={suite} runs={runs} now={now} />
      ))}
    </ul>
  );
}

function SuiteRow({
  suite,
  runs,
  now,
}: {
  suite: string;
  runs: EvalRun[];
  now: number;
}) {
  const latest = runs.find((run) => run.status !== "running") ?? runs[0];
  const recent = runs.filter(
    (run) => now - Date.parse(run.started_at) <= trendDays * dayMs,
  );
  return (
    <li className="space-y-2 rounded border border-zinc-800 px-3 py-2">
      <div className="flex items-baseline justify-between gap-2">
        <h3 className="min-w-0 truncate text-sm">{suite}</h3>
        <output
          aria-label={`Latest score for ${suite}`}
          className="text-lg font-medium tabular-nums"
        >
          {latest ? percent(latest) : "No score"}
        </output>
      </div>
      <Trend suite={suite} runs={recent} now={now} />
    </li>
  );
}

/** One dot per run: time runs left to right, the score bottom (0%) to top (100%). */
function Trend({
  suite,
  runs,
  now,
}: {
  suite: string;
  runs: EvalRun[];
  now: number;
}) {
  return (
    <div className="text-xs text-zinc-400">
      <div className="flex gap-2">
        <div
          aria-hidden="true"
          className="flex h-12 flex-col justify-between text-right leading-none tabular-nums"
        >
          <span>100%</span>
          <span>0%</span>
        </div>
        <div className="h-12 flex-1 border-y border-zinc-800 px-1.5">
          <ul
            aria-label={`30-day trend for ${suite}`}
            className="relative h-full"
          >
            {runs.map((run) => {
              const age = (now - Date.parse(run.started_at)) / dayMs;
              const left = Math.max(0, Math.min(1, 1 - age / trendDays));
              const value = score(run);
              const label = `${day(run.started_at)}: ${percent(run)}`;
              return (
                <li
                  key={run.id}
                  data-run-id={run.id}
                  title={label}
                  className="absolute -translate-x-1/2 translate-y-1/2 p-1"
                  style={{
                    left: `${left * 100}%`,
                    bottom: `${(value ?? 0) * 100}%`,
                  }}
                >
                  <span
                    aria-hidden="true"
                    className={`block h-2 w-2 rounded-full ring-2 ring-[#111113] ${value === null ? "border border-zinc-500 bg-[#111113]" : "bg-sky-500"}`}
                  />
                  <span className="sr-only">{label}</span>
                </li>
              );
            })}
          </ul>
        </div>
      </div>
      <p aria-hidden="true" className="mt-1.5 flex justify-between pl-10">
        <span>30 days ago</span>
        <span>Today</span>
      </p>
    </div>
  );
}

/** Runs per suite, newest first; suites in name order. */
function bySuite(runs: EvalRun[]): [string, EvalRun[]][] {
  const unique = new Map(runs.map((run) => [run.id, run]));
  const newest = [...unique.values()].sort(
    (a, b) => Date.parse(b.started_at) - Date.parse(a.started_at),
  );
  const suites = new Map<string, EvalRun[]>();
  for (const run of newest) {
    const found = suites.get(run.suite);
    if (found) {
      found.push(run);
    } else {
      suites.set(run.suite, [run]);
    }
  }
  return [...suites].sort(([a], [b]) => a.localeCompare(b));
}

function score(run: EvalRun): number | null {
  const value = run.summary.score;
  return typeof value === "number" ? Math.max(0, Math.min(1, value)) : null;
}

function percent(run: EvalRun): string {
  const value = score(run);
  return value === null ? "No score" : `${Math.round(value * 100)}%`;
}

function day(iso: string): string {
  return new Date(iso).toLocaleDateString(undefined, {
    month: "short",
    day: "numeric",
  });
}
