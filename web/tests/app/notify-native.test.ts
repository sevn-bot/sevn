import { expect, vi } from "vitest";
import {
  type HostEvent,
  handleNoticeAction,
  type NoticeActionDeps,
  nativeNoticeFor,
} from "../../src/app/notify.ts";
import type { DeviceScope } from "../../src/client/profiles.ts";
import { red } from "../support/red.ts";

/**
 * Plan 0072 D5, W1.3: native notifications in the Linux app.
 *
 * Pinned in `web/src/app/notify.ts`:
 * - `nativeNoticeFor(hostId, hostName, scope, event)`: `pending.created` kind=approval → tag
 *   `pending:<hostId>:<pending_id>`, actions owner ? open/approve/deny : open; kind=question →
 *   same tag, open; `turn.finished` status=failed → tag `turn:<hostId>:<turn_id>`, open;
 *   anything else or a malformed payload → null.
 * - `handleNoticeAction({tag, action}, deps)`: approve/deny on a pending tag answers only when
 *   `scopeFor(host) === "owner"` ("answered"); otherwise it never answers and opens the host
 *   ("opened"); open → open(host) ("opened"); a malformed tag or unknown action → "ignored".
 */

const HOST = "host_6giyhl5vrqjpbthvtlx5xf2va4";
const NAME = "Mac mini";

function pending(kind: string, extra: Record<string, unknown> = {}): HostEvent {
  return {
    k: "pending.created",
    d: {
      pending_id: "pnd_01",
      turn_id: "turn_01",
      agent_id: "agt_01",
      kind,
      ...extra,
    },
  };
}

function finished(status: string, extra: Record<string, unknown> = {}) {
  return {
    k: "turn.finished",
    d: { turn_id: "turn_07", agent_id: "agt_01", status, ...extra },
  } satisfies HostEvent;
}

function deps(scope: DeviceScope | undefined) {
  const answer = vi.fn<NoticeActionDeps["answer"]>(() => Promise.resolve());
  const open = vi.fn<NoticeActionDeps["open"]>();
  const scopeFor = vi.fn<NoticeActionDeps["scopeFor"]>(() => scope);
  return { deps: { answer, open, scopeFor }, answer, open, scopeFor };
}

// ---- nativeNoticeFor ----------------------------------------------------------------------

red("W3")("an approval for an owner offers open, approve and deny", () => {
  const notice = nativeNoticeFor(HOST, NAME, "owner", pending("approval"));
  expect(notice).not.toBeNull();
  expect(notice?.tag).toBe(`pending:${HOST}:pnd_01`);
  expect(notice?.actions).toEqual(["open", "approve", "deny"]);
  expect(notice?.title.trim()).not.toBe("");
  expect(typeof notice?.body).toBe("string");
  expect(`${notice?.title} ${notice?.body}`).toContain(NAME);
});

red("W3")("an approval for a member or read-only device only opens", () => {
  for (const scope of ["member", "read_only"] as const) {
    const notice = nativeNoticeFor(HOST, NAME, scope, pending("approval"));
    expect(notice?.tag, scope).toBe(`pending:${HOST}:pnd_01`);
    expect(notice?.actions, scope).toEqual(["open"]);
  }
});

red("W3")("a question only opens, even for an owner", () => {
  for (const scope of ["owner", "member", "read_only"] as const) {
    const notice = nativeNoticeFor(HOST, NAME, scope, pending("question"));
    expect(notice?.tag, scope).toBe(`pending:${HOST}:pnd_01`);
    expect(notice?.actions, scope).toEqual(["open"]);
  }
});

red("W3")("a failed turn notifies with a turn tag", () => {
  const notice = nativeNoticeFor(HOST, NAME, "owner", finished("failed"));
  expect(notice?.tag).toBe(`turn:${HOST}:turn_07`);
  expect(notice?.actions).toEqual(["open"]);
  expect(notice?.title.trim()).not.toBe("");
});

red("W3")(
  "other events and finished turns that did not fail are silent",
  () => {
    const silent: HostEvent[] = [
      finished("done"),
      finished("completed"),
      finished("cancelled"),
      { k: "turn.started", d: { turn_id: "turn_07", agent_id: "agt_01" } },
      { k: "pending.resolved", d: { pending_id: "pnd_01" } },
      { k: "message.created", d: { kind: "approval", pending_id: "pnd_01" } },
      { k: "", d: {} },
    ];
    for (const event of silent) {
      expect(nativeNoticeFor(HOST, NAME, "owner", event), event.k).toBeNull();
    }
  },
);

red("W3")("malformed payloads are silent, never a throw", () => {
  const malformed: HostEvent[] = [
    pending("approval", { pending_id: undefined }),
    pending("approval", { pending_id: 42 }),
    pending("approval", { pending_id: "" }),
    pending("unknown"),
    { k: "pending.created", d: { pending_id: "pnd_01" } },
    finished("failed", { turn_id: undefined }),
    finished("failed", { turn_id: 7 }),
    { k: "turn.finished", d: { turn_id: "turn_07" } },
  ];
  for (const event of malformed) {
    expect(
      nativeNoticeFor(HOST, NAME, "owner", event),
      JSON.stringify(event),
    ).toBeNull();
  }
});

// ---- handleNoticeAction -------------------------------------------------------------------

red("W3")(
  "approve and deny from an owner profile answer the pending",
  async () => {
    for (const decision of ["approve", "deny"] as const) {
      const d = deps("owner");
      const result = await handleNoticeAction(
        { tag: `pending:${HOST}:pnd_01`, action: decision },
        d.deps,
      );
      expect(result, decision).toBe("answered");
      expect(d.answer).toHaveBeenCalledTimes(1);
      expect(d.answer).toHaveBeenCalledWith(HOST, "pnd_01", decision);
      expect(d.scopeFor).toHaveBeenCalledWith(HOST);
      expect(d.open).not.toHaveBeenCalled();
    }
  },
);

red("W3")("approve and deny never answer without the owner scope", async () => {
  for (const scope of ["member", "read_only", undefined] as const) {
    for (const decision of ["approve", "deny"] as const) {
      const d = deps(scope);
      const result = await handleNoticeAction(
        { tag: `pending:${HOST}:pnd_01`, action: decision },
        d.deps,
      );
      expect(result, `${scope} ${decision}`).toBe("opened");
      expect(d.answer, `${scope} ${decision}`).not.toHaveBeenCalled();
      expect(d.open).toHaveBeenCalledWith(HOST);
    }
  }
});

red("W3")("open opens the host for pending and turn tags", async () => {
  for (const tag of [`pending:${HOST}:pnd_01`, `turn:${HOST}:turn_07`]) {
    const d = deps("owner");
    expect(await handleNoticeAction({ tag, action: "open" }, d.deps), tag).toBe(
      "opened",
    );
    expect(d.open).toHaveBeenCalledWith(HOST);
    expect(d.answer).not.toHaveBeenCalled();
  }
});

red("W3")("approve on a turn tag never answers", async () => {
  const d = deps("owner");
  const result = await handleNoticeAction(
    { tag: `turn:${HOST}:turn_07`, action: "approve" },
    d.deps,
  );
  expect(["opened", "ignored"]).toContain(result);
  expect(d.answer).not.toHaveBeenCalled();
});

red("W3")("malformed tags and unknown actions are ignored", async () => {
  const cases = [
    { tag: "", action: "approve" },
    { tag: "pending:", action: "approve" },
    { tag: `pending:${HOST}`, action: "approve" },
    { tag: "pending::pnd_01", action: "approve" },
    { tag: `pending:${HOST}:`, action: "approve" },
    { tag: `other:${HOST}:pnd_01`, action: "approve" },
    { tag: `pending:${HOST}:pnd_01`, action: "snooze" },
    { tag: `pending:${HOST}:pnd_01`, action: "" },
    { tag: `pending:${HOST}:pnd_01`, action: "APPROVE" },
  ];
  for (const event of cases) {
    const d = deps("owner");
    expect(await handleNoticeAction(event, d.deps), JSON.stringify(event)).toBe(
      "ignored",
    );
    expect(d.answer).not.toHaveBeenCalled();
    expect(d.open).not.toHaveBeenCalled();
  }
});
