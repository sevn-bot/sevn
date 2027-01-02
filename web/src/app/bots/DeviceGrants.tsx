import { type FormEvent, useState } from "react";
import type {
  DeviceGrantRecord,
  DeviceRecord,
} from "../../client/connection.ts";
import { CAP_LABELS, isWebCap, WEB_CAPS } from "../../client/device/index.ts";
import { useCall, useHostClient } from "../../client/hooks.ts";

const OTHER_LABELS: Record<string, string> = {
  "device.screen": "Screen",
  "device.shell": "Shell",
  "device.contacts": "Contacts",
  "device.calendar": "Calendar",
};

function capLabel(cap: string): string {
  return isWebCap(cap) ? CAP_LABELS[cap] : (OTHER_LABELS[cap] ?? cap);
}

/**
 * Details tab (plan 0085 D3, D11f): which devices this bot may use without asking, with
 * revoke, and a form to allow one. The card in the chat ("Always allow for this bot") makes
 * the same grant; precise location can only be granted here.
 */
export function DeviceGrants({ botId }: { botId: string }) {
  const host = useHostClient();
  const grants = useCall("device_grants.list", { bot_id: botId });
  const devices = useCall("devices.list", {});
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState("");
  const names = new Map(
    (devices.data?.devices ?? []).map((device) => [device.id, device.name]),
  );
  const live = (grants.data?.grants ?? []).filter(
    (grant) => grant.revoked_at === null,
  );

  async function revoke(grant: DeviceGrantRecord): Promise<void> {
    setBusy(grant.id);
    setError("");
    try {
      await host.call("device_grants.revoke", { id: grant.id });
    } catch (caught) {
      setError(
        caught instanceof Error ? caught.message : "Could not revoke access.",
      );
    } finally {
      setBusy(null);
      void grants.refetch();
    }
  }

  return (
    <section aria-label="Device access" className="space-y-2">
      <h3>Device access</h3>
      {error ? (
        <p role="alert" className="text-sm text-red-300">
          {error}
        </p>
      ) : null}
      {grants.isError ? (
        <p className="text-sm text-zinc-400">Device access is unavailable.</p>
      ) : grants.isPending ? (
        <p className="text-sm text-zinc-400">Loading…</p>
      ) : live.length === 0 ? (
        <p className="text-sm text-zinc-400">
          This bot asks before it uses any of your devices.
        </p>
      ) : (
        <ul className="space-y-2">
          {live.map((grant) => (
            <li
              key={grant.id}
              className="flex flex-wrap items-baseline gap-2 text-sm"
            >
              <span className="font-medium">
                {names.get(grant.device_id) ?? grant.device_id}
              </span>
              <span className="text-zinc-400">
                {capLabel(grant.cap)}
                {grant.options.precise === true ? " (precise)" : ""}
              </span>
              <button
                type="button"
                className="underline"
                disabled={busy !== null}
                onClick={() => {
                  void revoke(grant);
                }}
              >
                Revoke
              </button>
            </li>
          ))}
        </ul>
      )}
      <GrantForm
        botId={botId}
        devices={(devices.data?.devices ?? []).filter(
          (device) => device.revoked_at === null,
        )}
        onGranted={() => void grants.refetch()}
      />
    </section>
  );
}

/** A browser can only ever offer the web capabilities; other devices may offer any. */
function grantable(device: DeviceRecord | undefined): string[] {
  return device === undefined || device.platform === "web"
    ? [...WEB_CAPS]
    : [...WEB_CAPS, ...Object.keys(OTHER_LABELS)];
}

function GrantForm({
  botId,
  devices,
  onGranted,
}: {
  botId: string;
  devices: DeviceRecord[];
  onGranted: () => void;
}) {
  const host = useHostClient();
  const [deviceId, setDeviceId] = useState("");
  const [cap, setCap] = useState("");
  const [precise, setPrecise] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const caps = grantable(devices.find((device) => device.id === deviceId));

  async function submit(event: FormEvent): Promise<void> {
    event.preventDefault();
    if (deviceId === "" || cap === "") return;
    setBusy(true);
    setError("");
    try {
      await host.call("device_grants.grant", {
        device_id: deviceId,
        bot_id: botId,
        cap,
        options: cap === "device.location" && precise ? { precise: true } : {},
      });
      setCap("");
      setPrecise(false);
      onGranted();
    } catch (caught) {
      setError(
        caught instanceof Error ? caught.message : "Could not allow access.",
      );
    } finally {
      setBusy(false);
    }
  }

  return (
    <form
      className="flex flex-wrap items-end gap-2 text-sm"
      onSubmit={(event) => void submit(event)}
    >
      <label>
        Device
        <select
          className="ml-1 rounded border border-zinc-700 bg-zinc-900 px-2 py-1"
          value={deviceId}
          onChange={(event) => {
            const next = devices.find(
              (device) => device.id === event.target.value,
            );
            setDeviceId(event.target.value);
            if (!grantable(next).includes(cap)) setCap("");
          }}
        >
          <option value="">Choose…</option>
          {devices.map((device) => (
            <option key={device.id} value={device.id}>
              {device.name}
            </option>
          ))}
        </select>
      </label>
      <label>
        Capability
        <select
          className="ml-1 rounded border border-zinc-700 bg-zinc-900 px-2 py-1"
          value={cap}
          onChange={(event) => {
            setCap(event.target.value);
            setPrecise(false);
          }}
        >
          <option value="">Choose…</option>
          {caps.map((item) => (
            <option key={item} value={item}>
              {capLabel(item)}
            </option>
          ))}
        </select>
      </label>
      {cap === "device.location" ? (
        <label>
          <input
            type="checkbox"
            className="mr-1"
            checked={precise}
            onChange={(event) => setPrecise(event.target.checked)}
          />
          Precise location
        </label>
      ) : null}
      <button
        type="submit"
        className="rounded border border-zinc-700 px-3 py-1"
        disabled={busy || deviceId === "" || cap === ""}
      >
        Allow access
      </button>
      {error ? (
        <p role="alert" className="w-full text-red-300">
          {error}
        </p>
      ) : null}
    </form>
  );
}
