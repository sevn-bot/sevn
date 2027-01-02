import { useEffect, useState } from "react";
import {
  CAP_LABELS,
  DeviceRefusal,
  enableCap,
  hasNotificationApi,
  isCapEnabled,
  onCapsChange,
  setCapEnabled,
  WEB_CAPS,
  type WebCap,
} from "../../client/device/index.ts";

const HINTS: Record<WebCap, string> = {
  "device.camera":
    "A bot may take a photo or a short clip while this tab is open.",
  "device.location":
    "A bot may ask where this device is (about 1 km unless granted precise).",
  "device.notify":
    "A bot may show you a notification and read which button you chose.",
  "device.files": "A bot may ask you to pick a file to send it.",
};

function blockedText(cap: WebCap): string {
  return `${CAP_LABELS[cap]} access was blocked or denied by the browser. Allow it in this site's browser settings, then try again.`;
}

/**
 * Settings → This device (plan 0085 D6, D7): the app toggle for each web capability. The
 * first time one is turned on the browser asks its own permission once; a refusal leaves
 * it off. A bot still needs the owner's grant for this device (the card in the chat).
 */
export function DeviceCaps() {
  const [enabled, setEnabled] = useState(() =>
    WEB_CAPS.filter((cap) => isCapEnabled(cap)),
  );
  const [busy, setBusy] = useState<WebCap | null>(null);
  const [problem, setProblem] = useState("");

  useEffect(
    () =>
      onCapsChange(() => {
        setEnabled(WEB_CAPS.filter((cap) => isCapEnabled(cap)));
      }),
    [],
  );

  async function flip(cap: WebCap): Promise<void> {
    setProblem("");
    if (isCapEnabled(cap)) {
      setCapEnabled(cap, false);
      return;
    }
    setBusy(cap);
    try {
      await enableCap(cap);
    } catch (error) {
      setProblem(
        error instanceof DeviceRefusal && error.reason === "unavailable"
          ? `${CAP_LABELS[cap]} is not available in this browser.`
          : blockedText(cap),
      );
    } finally {
      setBusy(null);
    }
  }

  return (
    <section aria-label="This device" className="space-y-3">
      <h1 className="text-lg font-medium">Settings → This device</h1>
      <p className="text-sm text-zinc-400">
        Choose what bots may use on this browser. Each bot also needs your
        approval for this device the first time it asks.
      </p>
      {problem ? (
        <p role="alert" className="text-sm text-red-300">
          {problem}
        </p>
      ) : null}
      <ul className="space-y-2">
        {WEB_CAPS.map((cap) => {
          const on = enabled.includes(cap);
          const hintId = `device-cap-${cap.replace(".", "-")}`;
          return (
            <li
              key={cap}
              className="flex items-start justify-between gap-3 rounded border border-zinc-800 px-3 py-2"
            >
              <div>
                <p className="text-sm font-medium">{CAP_LABELS[cap]}</p>
                <p id={hintId} className="text-xs text-zinc-400">
                  {HINTS[cap]}
                  {cap === "device.notify" && !hasNotificationApi()
                    ? " This browser shows them as a banner inside the page."
                    : ""}
                </p>
              </div>
              <button
                type="button"
                role="switch"
                aria-checked={on}
                aria-label={CAP_LABELS[cap]}
                aria-describedby={hintId}
                disabled={busy !== null}
                className={`rounded px-3 py-1 text-sm ${on ? "bg-zinc-100 text-zinc-950" : "border border-zinc-700"}`}
                onClick={() => {
                  void flip(cap);
                }}
              >
                {on ? "On" : "Off"}
              </button>
            </li>
          );
        })}
      </ul>
    </section>
  );
}
