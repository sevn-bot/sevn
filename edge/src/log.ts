/**
 * Structured edge logging (plan 0080 D4). Bodies, headers, tokens, envelopes and credentials
 * are never passed to this function; the allowlist is a second line of defence.
 */
const ALLOWED_FIELDS = new Set([
  "host_id",
  "route_id",
  "peer",
  "status",
  "code",
  "reason",
]);

export function log(event: string, fields: Record<string, unknown> = {}): void {
  const out: Record<string, unknown> = { log: event };
  for (const [key, value] of Object.entries(fields)) {
    if (!ALLOWED_FIELDS.has(key)) {
      continue;
    }
    if (
      typeof value === "string" ||
      typeof value === "number" ||
      typeof value === "boolean"
    ) {
      out[key] = value;
    }
  }
  console.log(JSON.stringify(out));
}
