import { useSyncExternalStore } from "react";
import {
  CAP_LABELS,
  deviceActivity,
  isWebCap,
  notifyPrompts,
  pickPrompts,
} from "../../client/device/index.ts";

// Notifications are not a sensor: only these show the in-use banner.
const WATCHED = new Set(["device.camera", "device.location", "device.files"]);

/**
 * What a bot is using on this browser right now (plan 0085 D7): a `status` banner while a
 * camera, location or file call runs, plus the page prompts the device providers need: the
 * notification banner where the Notifications API is missing (iOS Safari outside an
 * installed web app), and "Choose file" when a pick arrived without a user gesture.
 */
export function InUse() {
  const running = useSyncExternalStore(
    deviceActivity.subscribe,
    deviceActivity.current,
  );
  const notices = useSyncExternalStore(
    (fn) => notifyPrompts.subscribe(fn),
    () => notifyPrompts.current(),
  );
  const picks = useSyncExternalStore(
    (fn) => pickPrompts.subscribe(fn),
    () => pickPrompts.current(),
  );
  const inUse = [
    ...new Set(
      running
        .map((call) => call.cap)
        .filter((cap) => WATCHED.has(cap) && isWebCap(cap)),
    ),
  ].map((cap) => (isWebCap(cap) ? CAP_LABELS[cap] : cap));

  return (
    <>
      {inUse.length > 0 ? (
        <div
          role="status"
          className="border-b border-amber-700 bg-amber-950 px-4 py-2 text-sm text-amber-100"
        >
          {`A bot is using this device: ${inUse.join(", ")}`}
        </div>
      ) : null}
      {notices.map((notice) => (
        <div
          key={notice.call_id}
          role="alertdialog"
          aria-labelledby={`notify-${notice.call_id}`}
          aria-describedby={`notify-body-${notice.call_id}`}
          className="space-y-2 border-b border-zinc-700 bg-zinc-900 px-4 py-3"
        >
          <p id={`notify-${notice.call_id}`} className="font-medium">
            {notice.title}
          </p>
          <p id={`notify-body-${notice.call_id}`} className="text-sm">
            {notice.body}
          </p>
          <div className="flex flex-wrap gap-2">
            {notice.actions.map((action) => (
              <button
                key={action}
                type="button"
                className="rounded border border-zinc-700 px-3 py-1 text-sm"
                onClick={() => {
                  notice.answer(action);
                }}
              >
                {action}
              </button>
            ))}
          </div>
        </div>
      ))}
      {picks.map((pick) => (
        <div
          key={pick.call_id}
          role="alertdialog"
          aria-label="A bot asks for a file"
          className="space-y-2 border-b border-zinc-700 bg-zinc-900 px-4 py-3"
        >
          <p className="font-medium">A bot asks for a file</p>
          {pick.prompt ? <p className="text-sm">{pick.prompt}</p> : null}
          <div className="flex flex-wrap gap-2">
            <button
              type="button"
              className="rounded bg-zinc-100 px-3 py-1 text-sm font-medium text-zinc-950"
              onClick={pick.choose}
            >
              Choose file
            </button>
            <button
              type="button"
              className="rounded border border-zinc-700 px-3 py-1 text-sm"
              onClick={pick.cancel}
            >
              Cancel
            </button>
          </div>
        </div>
      ))}
    </>
  );
}
