import { useState } from "react";
import type { ToolAction } from "../../client/activity.ts";
import { botPath } from "../routes.ts";

export function ActionsTab({
  actions,
  botId,
  hostId = null,
}: {
  actions: ToolAction[];
  botId: string;
  hostId?: string | null;
}) {
  const [expanded, setExpanded] = useState<number | null>(null);
  const items = Array.from(
    new Map(actions.map((action) => [action.seq, action])).values(),
  ).sort((a, b) => b.seq - a.seq);
  return items.length === 0 ? (
    <p>No actions yet.</p>
  ) : (
    <ol className="space-y-2">
      {items.map((action) => (
        <li key={action.seq}>
          <button
            className="w-full text-left"
            type="button"
            aria-expanded={expanded === action.seq}
            onClick={() =>
              setExpanded(expanded === action.seq ? null : action.seq)
            }
          >
            <span className="text-xs text-zinc-400">
              {action.kind}
              {action.exit_code != null ? ` · exit ${action.exit_code}` : ""}
            </span>
            <br />
            {action.name}
          </button>
          {expanded === action.seq ? (
            <div>
              {action.output ? (
                <pre className="whitespace-pre-wrap break-words">
                  {action.output}
                </pre>
              ) : null}
              <a
                className="underline"
                href={`${botPath(hostId, botId)}/agents/${encodeURIComponent(action.agent_id)}#turn-${encodeURIComponent(action.turn_id)}`}
              >
                Open turn
              </a>
            </div>
          ) : null}
        </li>
      ))}
    </ol>
  );
}
