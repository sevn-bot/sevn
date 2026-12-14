/**
 * Plan 0072 W1.5: a fake `org.freedesktop.Notifications` server on the session bus the app
 * shares with the test (the run is wrapped in `dbus-run-session`). It records every `Notify`
 * call and can send `ActionInvoked`, as a desktop notification daemon does when a button is
 * clicked. Built on `dbus-next` (pure JS).
 */
import dbus from "dbus-next";

export type Notice = {
  id: number;
  appName: string;
  summary: string;
  body: string;
  /** `[key, label, key, label, …]` as the spec sends them. */
  actions: string[];
};

const NAME = "org.freedesktop.Notifications";
const PATH = "/org/freedesktop/Notifications";

class Notifications extends dbus.interface.Interface {
  notices: Notice[] = [];
  private next = 1;

  constructor() {
    super(NAME);
  }

  Notify(
    appName: string,
    _replacesId: number,
    _appIcon: string,
    summary: string,
    body: string,
    actions: string[],
    _hints: unknown,
    _expireTimeout: number,
  ): number {
    const id = this.next;
    this.next += 1;
    this.notices.push({ id, appName, summary, body, actions });
    return id;
  }

  CloseNotification(_id: number): void {}

  GetCapabilities(): string[] {
    return ["actions", "body"];
  }

  GetServerInformation(): string[] {
    return ["sevn-e2e", "sevn", "0", "1.2"];
  }

  ActionInvoked(id: number, actionKey: string): [number, string] {
    return [id, actionKey];
  }

  NotificationClosed(id: number, reason: number): [number, number] {
    return [id, reason];
  }
}

Notifications.configureMembers({
  methods: {
    Notify: { inSignature: "susssasa{sv}i", outSignature: "u" },
    CloseNotification: { inSignature: "u", outSignature: "" },
    GetCapabilities: { inSignature: "", outSignature: "as" },
    GetServerInformation: { inSignature: "", outSignature: "ssss" },
  },
  signals: {
    ActionInvoked: { signature: "us" },
    NotificationClosed: { signature: "uu" },
  },
});

export type NotificationServer = {
  notices: () => Notice[];
  /** Clicks the button `actionKey` on notification `id`. */
  invoke: (id: number, actionKey: string) => void;
  stop: () => Promise<void>;
};

export async function startNotificationServer(): Promise<NotificationServer> {
  const bus = dbus.sessionBus();
  const server = new Notifications();
  bus.export(PATH, server);
  await bus.requestName(NAME, dbus.NameFlag.DO_NOT_QUEUE);
  return {
    notices: () => [...server.notices],
    invoke: (id, actionKey) => {
      server.ActionInvoked(id, actionKey);
    },
    stop: async () => {
      await bus.releaseName(NAME);
      bus.disconnect();
    },
  };
}
