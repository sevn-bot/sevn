/**
 * `device.notify.send` on the web (plan 0085 D7).
 *
 * With the Notifications API granted, a system notification is shown and a click answers
 * `{ action: "open" }`. The call becomes a page banner that `InUse` renders, an alert dialog
 * with one button per action, when:
 * - the API is missing (iOS Safari outside an installed web app);
 * - `new Notification` throws (Chrome on Android);
 * - the call has `actions` (D11e). Browsers offer notification buttons only through a service
 *   worker, which this app does not have, so a page notification cannot return the choice.
 */
import {
  DeviceRefusal,
  onAbort,
  type ProviderResult,
  Watched,
} from "./refusal.ts";

const DEFAULT_ACTIONS = ["Open", "Dismiss"];

export type NotifyPrompt = {
  call_id: string;
  title: string;
  body: string;
  actions: string[];
  answer: (action: string) => void;
};

/** Page banners waiting for an answer, newest last. */
export const notifyPrompts = new Watched<NotifyPrompt>();

type NotificationApi = {
  permission: NotificationPermission;
  requestPermission: () => Promise<NotificationPermission>;
  new (title: string, options?: NotificationOptions): Notification;
};

function api(): NotificationApi | undefined {
  const value = (globalThis as { Notification?: NotificationApi }).Notification;
  return value === undefined || value === null ? undefined : value;
}

export function hasNotificationApi(): boolean {
  return api() !== undefined;
}

export function notificationPermission(): NotificationPermission | undefined {
  return api()?.permission;
}

/**
 * Ask the OS once, from the Settings toggle. Without the API the page banner is used, so
 * this succeeds; a refused prompt throws `os_permission_denied`.
 */
export async function askNotifyPermission(): Promise<void> {
  const notification = api();
  if (notification === undefined || notification.permission === "granted") {
    return;
  }
  if (notification.permission === "denied") {
    throw new DeviceRefusal("os_permission_denied");
  }
  const answer = await notification.requestPermission();
  if (answer !== "granted") throw new DeviceRefusal("os_permission_denied");
}

export async function notifyCall(
  callId: string,
  action: string,
  args: Record<string, unknown>,
  signal: AbortSignal | undefined,
): Promise<ProviderResult> {
  if (action !== "send") throw new DeviceRefusal("unsupported");
  const title = typeof args.title === "string" ? args.title : "";
  const body = typeof args.body === "string" ? args.body : "";
  const actions = Array.isArray(args.actions)
    ? args.actions.filter((item): item is string => typeof item === "string")
    : [];
  const onPage = async (): Promise<ProviderResult> => ({
    data: { action: await banner(callId, title, body, actions, signal) },
  });
  const notification = api();
  if (notification === undefined) return onPage();
  let permission = notification.permission;
  if (actions.length > 0 && permission !== "denied") return onPage();
  if (permission === "default") {
    permission = await notification.requestPermission();
  }
  if (permission !== "granted") {
    throw new DeviceRefusal("os_permission_denied");
  }
  signal?.throwIfAborted();
  let shown: Notification;
  try {
    shown = new notification(title, { body });
  } catch {
    return onPage();
  }
  return { data: { action: await clicked(shown, signal) } };
}

function clicked(
  shown: Notification,
  signal: AbortSignal | undefined,
): Promise<string> {
  return new Promise((resolve) => {
    onAbort(signal, () => shown.close());
    shown.onclick = () => {
      window.focus();
      shown.close();
      resolve("open");
    };
    shown.onclose = () => {
      resolve("dismissed");
    };
  });
}

function banner(
  callId: string,
  title: string,
  body: string,
  actions: string[],
  signal: AbortSignal | undefined,
): Promise<string> {
  return new Promise((resolve, reject) => {
    const prompt: NotifyPrompt = {
      call_id: callId,
      title,
      body,
      actions: actions.length > 0 ? actions : DEFAULT_ACTIONS,
      answer: (chosen) => {
        notifyPrompts.remove(prompt);
        resolve(chosen);
      },
    };
    notifyPrompts.add(prompt);
    onAbort(signal, (reason) => {
      notifyPrompts.remove(prompt);
      reject(reason);
    });
  });
}
