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

// Native notifications in the Linux app (plan 0072 D5): approvals, questions and failed turns
// from any paired host become desktop notifications; their actions come back here.
import type {
  NativeNotice,
  NativeNoticeAction,
  NoticeActionEvent,
} from "../client/platform.ts";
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

function text(value: unknown): string | null {
  return typeof value === "string" && value !== "" ? value : null;
}

/**
 * The native notice for a host event, or null when the event is not one the app announces
 * (or is malformed). Only an owner gets Approve and Deny on an approval.
 */
export function nativeNoticeFor(
  hostId: string,
  hostName: string,
  scope: DeviceScope,
  event: HostEvent,
): NativeNotice | null {
  const data = event.d;
  if (event.k === "pending.created") {
    const pendingId = text(data.pending_id);
    if (pendingId === null) {
      return null;
    }
    const tag = `pending:${hostId}:${pendingId}`;
    if (data.kind === "approval") {
      const actions: NativeNoticeAction[] =
        scope === "owner" ? ["open", "approve", "deny"] : ["open"];
      return {
        title: "Approval needed",
        body: `A bot on ${hostName} is waiting for your approval.`,
        tag,
        actions,
      };
    }
    if (data.kind === "question") {
      return {
        title: "A bot has a question",
        body: `A bot on ${hostName} is waiting for your answer.`,
        tag,
        actions: ["open"],
      };
    }
    return null;
  }
  if (event.k === "turn.finished" && data.status === "failed") {
    const turnId = text(data.turn_id);
    return turnId === null
      ? null
      : {
          title: "A turn failed",
          body: `A bot on ${hostName} stopped with an error.`,
          tag: `turn:${hostId}:${turnId}`,
          actions: ["open"],
        };
  }
  return null;
}

const ACTIONS: ReadonlySet<string> = new Set(["open", "approve", "deny"]);

/**
 * Act on a notification action. Approve and Deny answer the pending only for an owner profile;
 * anyone else (or a failed answer) gets the host opened so they can act there.
 */
export async function handleNoticeAction(
  event: NoticeActionEvent,
  deps: NoticeActionDeps,
): Promise<NoticeActionResult> {
  const [kind, hostId, itemId, ...rest] = event.tag.split(":");
  if (
    (kind !== "pending" && kind !== "turn") ||
    hostId === undefined ||
    hostId === "" ||
    itemId === undefined ||
    itemId === "" ||
    rest.length > 0 ||
    !ACTIONS.has(event.action)
  ) {
    return "ignored";
  }
  if (
    event.action !== "open" &&
    kind === "pending" &&
    deps.scopeFor(hostId) === "owner"
  ) {
    try {
      await deps.answer(hostId, itemId, event.action as "approve" | "deny");
      return "answered";
    } catch {
      // Fall through: the owner answers in the app instead.
    }
  }
  deps.open(hostId);
  return "opened";
}
