/** Presence query validation (plan 0080 D4): signed by a paired device, verified by host. */
import { skewOk } from "./signal.ts";

export type PresenceQuery = { deviceId: string; ts: number; sig: string };

export function parsePresenceQuery(url: URL): PresenceQuery | null {
  const device = url.searchParams.get("device") ?? "";
  const tsText = url.searchParams.get("ts") ?? "";
  const sig = url.searchParams.get("sig") ?? "";
  if (device === "" || sig === "" || !/^\d+$/.test(tsText)) {
    return null;
  }
  const ts = Number(tsText);
  if (!skewOk(ts)) {
    return null;
  }
  return { deviceId: device, ts, sig };
}
