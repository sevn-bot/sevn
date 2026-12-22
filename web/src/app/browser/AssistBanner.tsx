/** The bot asked for help in its browser (plan 0060 D6): what it needs and a Done button. */
export function AssistBanner({
  reason,
  busy,
  onDone,
}: {
  reason: string;
  busy?: boolean;
  onDone: () => void;
}) {
  return (
    <section
      aria-label="Assist request"
      className="space-y-2 rounded-lg border border-amber-500 p-3"
    >
      <p>The bot needs your help: {reason}</p>
      <p className="text-zinc-400">
        Take control, finish the step in the browser below, then press Done.
      </p>
      <button type="button" disabled={busy} onClick={onDone}>
        Done
      </button>
    </section>
  );
}
