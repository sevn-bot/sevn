import { useEffect, useState } from "react";
import { type HotkeyStatus, platform } from "../../client/platform.ts";

function problem(caught: unknown): string {
  return caught instanceof Error ? caught.message : String(caught);
}

/**
 * The Linux app's own settings (plan 0072 D5): start at login, and how the global hotkey is
 * bound. Rendered only where the platform has them; a browser shows nothing.
 */
export function AppSettingsCard() {
  const { autostart, hotkey } = platform();
  const [enabled, setEnabled] = useState<boolean | null>(null);
  const [shortcut, setShortcut] = useState<HotkeyStatus | null>(null);
  const [error, setError] = useState("");

  useEffect(() => {
    let alive = true;
    autostart?.get().then(
      (value) => {
        if (alive) setEnabled(value);
      },
      (caught: unknown) => {
        if (alive) setError(problem(caught));
      },
    );
    hotkey?.status().then(
      (value) => {
        if (alive) setShortcut(value);
      },
      () => undefined,
    );
    return () => {
      alive = false;
    };
  }, [autostart, hotkey]);

  if (autostart === undefined && hotkey === undefined) {
    return null;
  }

  async function toggle(next: boolean): Promise<void> {
    setError("");
    try {
      await autostart?.set(next);
      setEnabled(next);
    } catch (caught) {
      setError(problem(caught));
    }
  }

  return (
    <section className="space-y-3 rounded border border-zinc-800 p-3">
      <h2 className="font-medium">This app</h2>
      {autostart === undefined ? null : (
        <label className="flex items-center gap-2 text-sm">
          <input
            type="checkbox"
            checked={enabled === true}
            disabled={enabled === null}
            onChange={(event) => {
              void toggle(event.target.checked);
            }}
          />
          Start sevn in the tray when you log in
        </label>
      )}
      {shortcut === null ? null : <HotkeyHelp status={shortcut} />}
      {error === "" ? null : (
        <p role="alert" className="text-sm text-red-300">
          {error}
        </p>
      )}
    </section>
  );
}

function BindList({ binds }: { binds: Array<[string, string | undefined]> }) {
  return binds.map(([name, text]) =>
    text === undefined ? null : (
      <div key={name}>
        <p className="text-zinc-400">{name}</p>
        <pre className="overflow-x-auto rounded bg-zinc-900 px-2 py-1 text-zinc-100">
          <code>{text}</code>
        </pre>
      </div>
    ),
  );
}

function HotkeyHelp({ status }: { status: HotkeyStatus }) {
  if (status.mode !== "fallback") {
    const global = status.hyprland_global ?? status.omarchy_global;
    return (
      <div className="space-y-2 text-sm">
        <p>
          <kbd>Super+Shift+S</kbd> shows or hides sevn
          {status.mode === "portal" ? " (through the desktop portal)." : "."}
        </p>
        {global === undefined ? null : (
          <>
            <p>
              Hyprland fires it only through a <code>global</code> bind. Add
              one:
            </p>
            <BindList
              binds={[
                ["Hyprland (hyprland.conf)", status.hyprland_global],
                [
                  "Omarchy (~/.config/hypr/bindings.lua)",
                  status.omarchy_global,
                ],
              ]}
            />
          </>
        )}
      </div>
    );
  }
  return (
    <div className="space-y-2 text-sm">
      <p>
        This desktop does not let sevn bind a global key. Add one that runs{" "}
        <code>sevn-app --toggle</code>:
      </p>
      <BindList
        binds={[
          ["Hyprland (hyprland.conf)", status.hyprland],
          ["Omarchy (~/.config/hypr/bindings.lua)", status.omarchy],
          ["GNOME", status.gnome],
        ]}
      />
    </div>
  );
}
