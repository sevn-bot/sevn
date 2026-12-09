import { useState } from "react";
import type { AuditEntry } from "../../client/connection.ts";
import { useCall, useHostClient } from "../../client/hooks.ts";

const pageSize = 25;

export function AuditLog() {
  const host = useHostClient();
  const first = useCall("audit.list", { limit: pageSize });
  const [more, setMore] = useState<AuditEntry[]>([]);
  const [last, setLast] = useState(false);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const rows = [...(first.data?.rows ?? []), ...more];

  async function next() {
    const after = rows.at(-1)?.id;
    if (after === undefined || loading) return;
    setLoading(true);
    setError("");
    try {
      const page = await host.call("audit.list", { after, limit: pageSize });
      setMore((prior) => [...prior, ...page.rows]);
      setLast(page.rows.length < pageSize);
    } catch (failure) {
      setError(
        failure instanceof Error
          ? failure.message
          : "Could not load the audit log.",
      );
    } finally {
      setLoading(false);
    }
  }

  return (
    <section aria-label="Audit log" className="space-y-3">
      <h2 className="text-sm font-medium">Audit log</h2>
      {first.isError || error ? (
        <p role="alert" className="text-sm text-red-300">
          {error || "Audit log is unavailable."}
        </p>
      ) : null}
      {first.data && rows.length === 0 ? (
        <p className="text-sm text-zinc-400">No audit entries.</p>
      ) : null}
      {rows.length ? (
        <ol className="divide-y divide-zinc-800">
          {rows.map((entry) => (
            <li className="flex flex-wrap gap-x-3 py-2 text-sm" key={entry.id}>
              <time dateTime={entry.at} className="text-zinc-400">
                {new Date(entry.at).toLocaleString()}
              </time>
              <span>{entry.action}</span>
              <span className="text-zinc-400">
                {entry.actor} · {entry.outcome}
              </span>
              {typeof entry.detail.exit_code === "string" ? (
                <span>Exit {entry.detail.exit_code}</span>
              ) : null}
            </li>
          ))}
        </ol>
      ) : null}
      {!last && (first.data?.rows.length ?? 0) === pageSize ? (
        <button
          type="button"
          className="text-sm underline"
          disabled={loading}
          onClick={() => {
            void next();
          }}
        >
          Load more audit entries
        </button>
      ) : null}
    </section>
  );
}
