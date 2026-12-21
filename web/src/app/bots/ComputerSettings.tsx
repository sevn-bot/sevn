import { useEffect, useState } from "react";
import { useCall, useHostClient } from "../../client/hooks.ts";

/**
 * The bot's computer-use switch (plan 0060 D10, D13). Computer use runs only
 * when both this switch and the host's `[computer_use] enabled` are on.
 */
export function ComputerSettings({
  enabled,
  hostEnabled,
  wayland = false,
  save,
}: {
  enabled: boolean;
  hostEnabled: boolean;
  wayland?: boolean;
  save: (enabled: boolean) => Promise<void>;
}) {
  const [value, setValue] = useState(enabled);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    setValue(enabled);
  }, [enabled]);

  function onChange(next: boolean): void {
    if (!hostEnabled || saving) {
      return;
    }
    setSaving(true);
    setError("");
    void save(next)
      .then(() => setValue(next))
      .catch(() => setError("Could not save. The confirmed setting is shown."))
      .finally(() => setSaving(false));
  }

  return (
    <div className="space-y-1 text-sm">
      <label className="flex items-center gap-2">
        <input
          type="checkbox"
          checked={value}
          disabled={!hostEnabled || saving}
          onChange={(event) => onChange(event.target.checked)}
        />
        Computer use
      </label>
      {hostEnabled ? null : (
        <p className="text-xs text-neutral-500">
          Off for every bot on this host. The host owner turns it on with
          computer_use.enabled = true in config.toml.
        </p>
      )}
      {wayland ? (
        <p className="text-xs text-neutral-500">
          This host runs Wayland: only X11 and XWayland windows can be driven.
          Use the browser tools for web pages and native Wayland apps.
        </p>
      ) : null}
      {error ? <p className="text-xs text-red-600">{error}</p> : null}
    </div>
  );
}

/** The bot's browser tools switch (plan 0060 D2). */
export function BrowserSettings({
  enabled,
  save,
}: {
  enabled: boolean;
  save: (enabled: boolean) => Promise<void>;
}) {
  const [value, setValue] = useState(enabled);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    setValue(enabled);
  }, [enabled]);

  function onChange(next: boolean): void {
    if (saving) {
      return;
    }
    setSaving(true);
    setError("");
    void save(next)
      .then(() => setValue(next))
      .catch(() => setError("Could not save. The confirmed setting is shown."))
      .finally(() => setSaving(false));
  }

  return (
    <div className="space-y-1 text-sm">
      <label className="flex items-center gap-2">
        <input
          type="checkbox"
          checked={value}
          disabled={saving}
          onChange={(event) => onChange(event.target.checked)}
        />
        Browser use
      </label>
      {error ? <p className="text-xs text-red-600">{error}</p> : null}
    </div>
  );
}

/** `ComputerSettings` for one bot, shown to the owner only. */
export function BotComputerSettings({ botId }: { botId: string }) {
  const host = useHostClient();
  const bot = useCall("bots.get", { bot_id: botId });
  const info = useCall("system.info", {});
  const caps = info.data?.caps;
  const scope = info.data?.session_scope;
  if (bot.data === undefined || caps === undefined) {
    return null;
  }
  if (scope !== undefined && scope !== "owner") {
    return null;
  }
  return (
    <>
      <BrowserSettings
        key={`${botId}:browser`}
        enabled={bot.data.browser_enabled !== false}
        save={async (next) => {
          await host.call("bots.update", {
            bot_id: botId,
            browser_enabled: next,
          });
          void bot.refetch();
        }}
      />
      <ComputerSettings
        key={`${botId}:computer`}
        enabled={bot.data.computer_use === true}
        hostEnabled={caps.computer_use === true}
        wayland={caps.computer_use_wayland === true}
        save={async (next) => {
          await host.call("bots.update", { bot_id: botId, computer_use: next });
          void bot.refetch();
        }}
      />
    </>
  );
}
