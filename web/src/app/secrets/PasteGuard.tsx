const secretPatterns = [
  /sk-ant-[A-Za-z0-9_-]{16,}/,
  /sk-[A-Za-z0-9_-]{16,}/,
  /gh[pousr]_[A-Za-z0-9]{20,}/,
  /xox[abprs]-[A-Za-z0-9-]{10,}/,
  /Bearer\s+(\S{8,})/,
  /AKIA[0-9A-Z]{16}/,
];

export function pastedSecret(text: string): string | undefined {
  for (const pattern of secretPatterns) {
    const match = pattern.exec(text);
    if (match) return match[1] ?? match[0];
  }
  return undefined;
}

export function looksLikeSecret(text: string): boolean {
  return pastedSecret(text) !== undefined;
}

export function PasteGuard({
  text,
  onSend,
  onMove,
  onCancel,
}: {
  text: string;
  onSend: () => void;
  onMove: () => void;
  onCancel?: () => void;
}) {
  if (!looksLikeSecret(text)) return null;
  return (
    <section
      role="alert"
      className="space-y-2 rounded-lg border border-amber-700 p-3"
    >
      <p>This looks like a key — move it to a secret field?</p>
      <div className="flex gap-2">
        <button type="button" onClick={onMove}>
          Move
        </button>
        <button type="button" onClick={onSend}>
          Send anyway
        </button>
        {onCancel ? (
          <button type="button" onClick={onCancel}>
            Cancel
          </button>
        ) : null}
      </div>
    </section>
  );
}
