/** Webhook ingress helpers (plan 0080 D4, D10): raw bodies forwarded, never stored/logged. */
import { toBase64 } from "./signal.ts";

export const MAX_HOOK_BODY = 1024 * 1024;
/** Response wait bound for a host socket (D4: <= 10 s). */
export const HOOK_TIMEOUT_MS = 10_000;

/** Only the webhook signature headers travel to the host; others are dropped. */
export function filteredHookHeaders(headers: Headers): Record<string, string> {
  const out: Record<string, string> = {};
  for (const name of ["X-Sevn-Delivery", "X-Sevn-Signature"]) {
    const value = headers.get(name);
    if (value !== null) {
      out[name] = value;
    }
  }
  return out;
}

export function encodeHookBody(bytes: Uint8Array): string {
  return toBase64(bytes);
}
