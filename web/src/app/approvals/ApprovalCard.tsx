import type { DeviceGrantCard } from "../../client/connection.ts";
import { useHostClient } from "../../client/hooks.ts";

export function ApprovalCard({
  pendingId,
  kind,
  name,
  args,
  card,
}: {
  pendingId: string;
  kind: string;
  name: string;
  args: Record<string, unknown>;
  /** Plan 0085 D3, D11a: a device-grant approval shows the call with its card's options. */
  card?: Pick<DeviceGrantCard, "text" | "options"> | null;
}) {
  const host = useHostClient();
  function answer(decision: "approve" | "deny"): void {
    void host
      .call("pending.answer", {
        pending_id: pendingId,
        answer: decision,
      })
      .catch(() => undefined);
  }

  function choose(optionId: string): void {
    void host
      .call("pending.answer", { pending_id: pendingId, option_id: optionId })
      .catch(() => undefined);
  }

  if (card !== undefined && card !== null) {
    return (
      <div className="space-y-2 rounded border border-zinc-800 px-3 py-2">
        <p className="text-sm">{card.text}</p>
        <p className="text-sm text-zinc-400">{name}</p>
        <p className="break-words font-mono text-sm">{JSON.stringify(args)}</p>
        <div className="flex flex-wrap gap-2">
          {card.options.map((option) => (
            <button
              key={option.id}
              type="button"
              className={
                option.id === "deny"
                  ? "rounded border border-zinc-700 px-3 py-1 text-sm"
                  : "rounded bg-zinc-100 px-3 py-1 text-sm font-medium text-zinc-950"
              }
              onClick={() => {
                choose(option.id);
              }}
            >
              {option.label}
            </button>
          ))}
        </div>
      </div>
    );
  }

  return (
    <div className="flex flex-wrap items-center gap-2 rounded border border-zinc-800 px-3 py-2">
      <p className="text-sm">{kind}</p>
      <p className="text-sm">{name}</p>
      <p className="text-sm">{JSON.stringify(args)}</p>
      <button
        type="button"
        className="rounded bg-zinc-100 px-3 py-1 text-sm font-medium text-zinc-950"
        onClick={() => {
          answer("approve");
        }}
      >
        Approve
      </button>
      <button
        type="button"
        className="rounded border border-zinc-700 px-3 py-1 text-sm"
        onClick={() => {
          answer("deny");
        }}
      >
        Deny
      </button>
    </div>
  );
}
