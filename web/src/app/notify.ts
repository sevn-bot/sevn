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
