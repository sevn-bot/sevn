/**
 * Plan 0072 WF: fakes for the desktop services the app talks to, on the session bus the run
 * shares (`dbus-run-session`): the OpenURI portal (F7 links) and a StatusNotifierWatcher whose
 * tray host can register later (F6, F2). Built on `dbus-next`.
 */
import { readFileSync } from "node:fs";
import dbus from "dbus-next";

const PORTAL = "org.freedesktop.portal.Desktop";
const PORTAL_PATH = "/org/freedesktop/portal/desktop";
const WATCHER = "org.kde.StatusNotifierWatcher";
const WATCHER_PATH = "/StatusNotifierWatcher";

class OpenUri extends dbus.interface.Interface {
  uris: string[] = [];
  constructor() {
    super("org.freedesktop.portal.OpenURI");
  }
  OpenURI(_parent: string, uri: string, _options: unknown): string {
    this.uris.push(uri);
    return `${PORTAL_PATH}/request/sevn_e2e/open_${this.uris.length}`;
  }
  get version(): number {
    return 4;
  }
}
OpenUri.configureMembers({
  methods: { OpenURI: { inSignature: "ssa{sv}", outSignature: "o" } },
  properties: { version: { signature: "u", access: "read" } },
});

export type OpenUriPortal = { uris: () => string[]; stop: () => Promise<void> };

/** Serves `org.freedesktop.portal.OpenURI` and records every URI it is asked to open. */
export async function startOpenUriPortal(): Promise<OpenUriPortal> {
  const bus = dbus.sessionBus();
  const portal = new OpenUri();
  bus.export(PORTAL_PATH, portal);
  await bus.requestName(PORTAL, dbus.NameFlag.DO_NOT_QUEUE);
  return {
    uris: () => [...portal.uris],
    stop: async () => {
      await bus.releaseName(PORTAL);
      bus.disconnect();
    },
  };
}

class Watcher extends dbus.interface.Interface {
  items: string[] = [];
  host = false;
  constructor() {
    super(WATCHER);
  }
  RegisterStatusNotifierItem(service: string): void {
    this.items.push(service);
  }
  RegisterStatusNotifierHost(_service: string): void {}
  get IsStatusNotifierHostRegistered(): boolean {
    return this.host;
  }
  get ProtocolVersion(): number {
    return 0;
  }
  get RegisteredStatusNotifierItems(): string[] {
    return [...this.items];
  }
  StatusNotifierHostRegistered(): void {}
}
Watcher.configureMembers({
  methods: {
    RegisterStatusNotifierItem: { inSignature: "s", outSignature: "" },
    RegisterStatusNotifierHost: { inSignature: "s", outSignature: "" },
  },
  properties: {
    IsStatusNotifierHostRegistered: { signature: "b", access: "read" },
    ProtocolVersion: { signature: "i", access: "read" },
    RegisteredStatusNotifierItems: { signature: "as", access: "read" },
  },
  signals: { StatusNotifierHostRegistered: { signature: "" } },
});

type Proxy = Record<string, (...args: unknown[]) => Promise<unknown>>;

export type TrayItem = {
  /** The waiting count the icon shows (`XAyatanaLabel`). */
  label: () => Promise<string>;
  /** The menu items: id, label, toggle state. */
  menu: () => Promise<Array<{ id: number; label?: string; state?: number }>>;
  click: (id: number) => Promise<void>;
};

export type FakeWatcher = {
  /** What registered with the watcher (an SNI object path or bus name). */
  items: () => string[];
  /** A tray host (a bar) registers now, as when waybar starts after the app. */
  registerHost: () => void;
  /** The app's StatusNotifierItem, found by its process name. */
  item: () => Promise<TrayItem>;
  stop: () => Promise<void>;
};

const within = <T>(ms: number, promise: Promise<T>): Promise<T> =>
  Promise.race([
    promise,
    new Promise<T>((_, reject) =>
      setTimeout(() => reject(new Error(`no D-Bus reply in ${ms} ms`)), ms),
    ),
  ]);

export async function startWatcher(
  hostRegistered: boolean,
): Promise<FakeWatcher> {
  const bus = dbus.sessionBus();
  const watcher = new Watcher();
  watcher.host = hostRegistered;
  bus.export(WATCHER_PATH, watcher);
  await bus.requestName(WATCHER, dbus.NameFlag.DO_NOT_QUEUE);
  return {
    items: () => [...watcher.items],
    registerHost: () => {
      watcher.host = true;
      watcher.StatusNotifierHostRegistered();
    },
    item: async () => {
      const path = watcher.items.find((item) => item.startsWith("/"));
      if (path === undefined) throw new Error("no item registered");
      const daemon = (
        await bus.getProxyObject(
          "org.freedesktop.DBus",
          "/org/freedesktop/DBus",
        )
      ).getInterface("org.freedesktop.DBus") as unknown as Proxy;
      const names = (await daemon.ListNames()) as string[];
      for (const name of names.filter((n) => n.startsWith(":"))) {
        const pid = (await daemon
          .GetConnectionUnixProcessID(name)
          .catch(() => 0)) as number;
        let comm = "";
        try {
          comm = readFileSync(`/proc/${pid}/comm`, "utf8").trim();
        } catch {
          continue;
        }
        if (comm !== "sevn-app") continue;
        try {
          const object = await within(2000, bus.getProxyObject(name, path));
          const props = object.getInterface(
            "org.freedesktop.DBus.Properties",
          ) as unknown as Proxy;
          const menuPath = (
            (await props.Get("org.kde.StatusNotifierItem", "Menu")) as {
              value: string;
            }
          ).value;
          const menu = (await bus.getProxyObject(name, menuPath)).getInterface(
            "com.canonical.dbusmenu",
          ) as unknown as Proxy;
          return {
            label: async () =>
              String(
                (
                  (await within(
                    5000,
                    props.Get("org.kde.StatusNotifierItem", "XAyatanaLabel"),
                  )) as { value: unknown }
                ).value,
              ),
            menu: async () => {
              const [, root] = (await within(
                5000,
                menu.GetLayout(0, -1, []),
              )) as [
                number,
                [
                  number,
                  unknown,
                  Array<{
                    value: [number, Record<string, { value: unknown }>];
                  }>,
                ],
              ];
              return root[2].map((child) => ({
                id: child.value[0],
                label: child.value[1].label?.value as string | undefined,
                state: child.value[1]["toggle-state"]?.value as
                  | number
                  | undefined,
              }));
            },
            click: async (id: number) => {
              await menu.Event(id, "clicked", new dbus.Variant("s", ""), 0);
            },
          };
        } catch {
          // Not the connection that serves the item.
        }
      }
      throw new Error(`no sevn-app connection serves ${path}`);
    },
    stop: async () => {
      await bus.releaseName(WATCHER).catch(() => undefined);
      bus.disconnect();
    },
  };
}
