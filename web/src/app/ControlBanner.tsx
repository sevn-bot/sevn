export function ControlBanner({
  level,
  dockerSocket,
}: {
  level: string;
  dockerSocket: boolean;
}) {
  if (level !== "full" && !dockerSocket) {
    return null;
  }
  return (
    <aside
      aria-label="Host permission warnings"
      className="space-y-1 rounded border border-amber-900 bg-amber-950/40 px-3 py-2 text-sm text-amber-200"
    >
      {level === "full" ? (
        <p>This host uses the full control profile.</p>
      ) : null}
      {dockerSocket ? (
        <p>Docker socket access is enabled in the host profile.</p>
      ) : null}
    </aside>
  );
}
