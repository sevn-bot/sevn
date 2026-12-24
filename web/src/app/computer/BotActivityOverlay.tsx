export type BotActivity = {
  actionId?: string;
  agentId?: string;
  tool: string;
  targetApp: string;
  targetWindow: string;
  status: string;
};

export function BotActivityOverlay({
  activity,
  busy,
  onStop,
}: {
  activity: BotActivity;
  busy: boolean;
  onStop: () => void;
}) {
  return (
    <section
      aria-label="Bot activity"
      className="rounded border border-amber-500 p-3 text-sm"
    >
      <h3>Bot activity</h3>
      <p>
        {activity.tool} · {activity.targetApp}
        {activity.targetWindow ? ` · ${activity.targetWindow}` : ""}
      </p>
      <button type="button" disabled={busy} onClick={onStop}>
        Stop bot
      </button>
    </section>
  );
}
