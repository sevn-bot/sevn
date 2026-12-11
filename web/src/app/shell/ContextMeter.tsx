import type { ContextUsage } from "../../client/activity.ts";

export function ContextMeter({ usage }: { usage: ContextUsage | null }) {
  if (!usage || usage.used_tokens === null || !usage.window_tokens)
    return <p className="text-xs text-zinc-400">Context usage unknown</p>;
  const percent = Math.max(
    0,
    Math.min(100, Math.round((100 * usage.used_tokens) / usage.window_tokens)),
  );
  return (
    <div className="flex items-center gap-2 text-xs text-zinc-400">
      <meter
        min={0}
        max={100}
        value={percent}
        aria-valuenow={percent}
        aria-label="Context window"
      />
      <span>{percent}% of context used</span>
      {usage.compactions.map((id) => (
        <span
          key={id}
          role="img"
          aria-label={`Compaction at ${id}`}
          title={`Compacted at ${id}`}
        >
          │
        </span>
      ))}
    </div>
  );
}
