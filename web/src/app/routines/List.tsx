import type { Routine, RoutineRun } from "../../client/connection.ts";

type ListItem = Pick<Routine, "id" | "name" | "enabled"> & Partial<Routine>;
const action =
  "rounded border border-zinc-700 px-2 py-1 text-xs hover:bg-zinc-800";

export function List({
  routines,
  onRun,
  onEdit,
  onPause,
  onCancel,
  onHistory,
  selected,
  history,
}: {
  routines: readonly ListItem[];
  onRun: (id: string) => unknown;
  onEdit?: (id: string) => void;
  onPause?: (id: string, paused: boolean) => unknown;
  onCancel?: (id: string) => unknown;
  onHistory?: (id: string) => void;
  selected?: string | null;
  history?: readonly RoutineRun[];
}) {
  if (routines.length === 0)
    return <p className="text-sm text-zinc-400">No routines yet.</p>;
  return (
    <ul className="space-y-2">
      {routines.map((routine) => {
        const paused = routine.status === "paused";
        const runs = selected === routine.id ? history : undefined;
        const failing =
          runs?.slice(0, 3).filter((run) => run.status === "failed").length ===
          3;
        return (
          <li
            key={routine.id}
            className="space-y-2 rounded border border-zinc-800 p-3"
          >
            <div className="flex items-center gap-2">
              <strong>{routine.name}</strong>
              {paused ? (
                <span className="text-sm text-zinc-400">Paused</span>
              ) : null}
              {failing ? (
                <span className="text-sm text-red-300">Repeated failures</span>
              ) : null}
            </div>
            {routine.route_id ? (
              <code className="block break-all text-xs text-zinc-400">
                /hooks/{routine.route_id}
              </code>
            ) : routine.next_run ? (
              <p className="text-sm text-zinc-400">
                Next run {new Date(routine.next_run).toLocaleString()}
              </p>
            ) : null}
            <div className="flex flex-wrap gap-2">
              <button
                type="button"
                className={action}
                onClick={() => {
                  void onRun(routine.id);
                }}
              >
                Run now
              </button>
              {onEdit ? (
                <button
                  type="button"
                  className={action}
                  onClick={() => onEdit(routine.id)}
                >
                  Edit
                </button>
              ) : null}
              {onPause ? (
                <button
                  type="button"
                  className={action}
                  onClick={() => {
                    void onPause(routine.id, paused);
                  }}
                >
                  {paused ? "Resume" : "Pause"}
                </button>
              ) : null}
              {onHistory ? (
                <button
                  type="button"
                  className={action}
                  onClick={() => onHistory(routine.id)}
                >
                  History
                </button>
              ) : null}
              {onCancel ? (
                <button
                  type="button"
                  className={action}
                  onClick={() => {
                    void onCancel(routine.id);
                  }}
                >
                  Cancel routine
                </button>
              ) : null}
            </div>
            {runs ? (
              <ol className="space-y-1 text-sm text-zinc-400">
                {runs.length === 0 ? (
                  <li>No runs yet.</li>
                ) : (
                  runs.map((run) => (
                    <li key={run.id}>
                      <time dateTime={run.scheduled_for}>
                        {new Date(run.scheduled_for).toLocaleString()}
                      </time>
                      {" · "}
                      {run.status}
                      {run.silent ? (
                        <span className="ml-2 rounded bg-zinc-800 px-1.5 py-0.5">
                          Silent
                        </span>
                      ) : null}
                      {typeof run.error?.message === "string" ? (
                        <span className="ml-2 text-red-300">
                          {run.error.message}
                        </span>
                      ) : null}
                    </li>
                  ))
                )}
              </ol>
            ) : null}
          </li>
        );
      })}
    </ul>
  );
}
