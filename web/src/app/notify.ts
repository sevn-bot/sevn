type Notice = {
  title: string;
  body: string;
  priority: "silent" | "normal" | "urgent";
};

export function requestNotificationPermission(): Promise<NotificationPermission> {
  if (typeof Notification !== "function") return Promise.resolve("denied");
  if (Notification.permission === "default")
    return Notification.requestPermission();
  return Promise.resolve(Notification.permission);
}

export function showNotification({ title, body, priority }: Notice): void {
  if (
    typeof Notification !== "function" ||
    Notification.permission !== "granted" ||
    priority === "silent"
  )
    return;
  try {
    new Notification(title, {
      body,
      requireInteraction: priority === "urgent",
    });
  } catch {
    // Some secure mobile browsers only support notifications from a service worker.
  }
}

export function showHostNotification(data: Record<string, unknown>): void {
  const { title, body, priority } = data;
  if (
    typeof title !== "string" ||
    typeof body !== "string" ||
    (priority !== "normal" && priority !== "urgent")
  )
    return;
  showNotification({ title, body, priority });
}

import type { NativeNotice, NoticeActionEvent } from "../client/platform.ts";
// Native notifications in the Linux app (plan 0072 D5). Implemented in W3.
import type { DeviceScope } from "../client/profiles.ts";

export type HostEvent = { k: string; d: Record<string, unknown> };

export type NoticeActionDeps = {
  scopeFor(hostId: string): DeviceScope | undefined;
  answer(
    hostId: string,
    pendingId: string,
    decision: "approve" | "deny",
  ): Promise<void>;
  open(hostId: string): void;
};

export type NoticeActionResult = "answered" | "opened" | "ignored";

export function nativeNoticeFor(
  _hostId: string,
  _hostName: string,
  _scope: DeviceScope,
  _event: HostEvent,
): NativeNotice | null {
  throw new Error("not implemented");
}

export function handleNoticeAction(
  _event: NoticeActionEvent,
  _deps: NoticeActionDeps,
): Promise<NoticeActionResult> {
  return Promise.reject(new Error("not implemented"));
}
