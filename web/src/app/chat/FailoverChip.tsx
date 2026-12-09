export function FailoverChip({
  runtime,
  reason,
}: {
  runtime: string;
  reason: string;
}) {
  return (
    <p className="inline-block rounded border border-amber-700 px-2 py-1 text-sm text-amber-300">
      Switched to {runtime}: {reason}
    </p>
  );
}
