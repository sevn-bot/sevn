/**
 * The device-grant card in the chat (plan 0085 D3, W3.R pin).
 *
 * `pending.list` records carry `card: { text, options: [{ id, label }], device_id, cap, risk }`
 * for a device-grant approval, `null` otherwise. The chat's approval card shows the card text
 * and one button per option (Allow once, Always allow for this bot, Deny) instead of
 * Approve / Deny; a click answers `pending.answer({ pending_id, option_id, op_id })` with no
 * `answer`. A record whose `card` is `null` keeps Approve / Deny.
 */
import { createElement } from "react";
import { expect, test } from "vitest";
import { loadChat, requestParams, startHarness } from "../chat/host.ts";
import { red } from "../support/red.ts";

const botId = "bot_nimbus";

function cardRecord(): Record<string, unknown> {
  return {
    id: "pend_card",
    turn_id: "turn_1",
    agent_id: "agent_1",
    kind: "approval",
    tool_call_id: "call_1",
    name: "device.camera.photo",
    args: { device: "dev_phone" },
    status: "waiting",
    card: {
      text: "Let Nimbus use Phone's camera?",
      options: [
        { id: "allow_once", label: "Allow once" },
        { id: "always", label: "Always allow for this bot" },
        { id: "deny", label: "Deny" },
      ],
      device_id: "dev_phone",
      cap: "device.camera",
      risk: "medium",
    },
  };
}

red("W4")(
  "a device-grant card shows its three options and answers with option_id",
  async () => {
    const harness = await startHarness({
      "messages.list": { messages: [], next_cursor: null },
      "agents.list": {
        agents: [{ id: "agent_1", title: "Nimbus", status: "waiting" }],
      },
      "pending.list": { pending: [cardRecord()] },
      "pending.answer": { id: "pend_card", status: "resolved" },
    });
    const testing = await import("@testing-library/react");
    try {
      const Chat = await loadChat();
      testing.render(createElement(Chat, { botId }));
      expect(
        await testing.screen.findByText("Let Nimbus use Phone's camera?"),
      ).toBeTruthy();
      expect(
        testing.screen.getByRole("button", { name: "Allow once" }),
      ).toBeTruthy();
      expect(testing.screen.getByRole("button", { name: "Deny" })).toBeTruthy();
      expect(
        testing.screen.queryByRole("button", { name: "Approve" }),
      ).toBeNull();
      testing.screen
        .getByRole("button", { name: "Always allow for this bot" })
        .click();
      await testing.waitFor(() => {
        expect(
          requestParams(harness.requests, "pending.answer").length,
        ).toBeGreaterThan(0);
      });
      const params = requestParams(harness.requests, "pending.answer").at(-1);
      expect(params?.pending_id).toBe("pend_card");
      expect(params?.option_id).toBe("always");
      expect(params).not.toHaveProperty("answer");
      expect(typeof params?.op_id).toBe("string");
    } finally {
      testing.cleanup();
      harness.stop();
    }
  },
);

// Holds today and must keep holding once W4 renders cards.
test("an approval with a null card keeps Approve and Deny", async () => {
  const harness = await startHarness({
    "messages.list": { messages: [], next_cursor: null },
    "agents.list": {
      agents: [{ id: "agent_1", title: "Nimbus", status: "waiting" }],
    },
    "pending.list": {
      pending: [
        {
          ...cardRecord(),
          id: "pend_floor",
          name: "device.shell.run",
          card: null,
        },
      ],
    },
    "pending.answer": { id: "pend_floor", status: "resolved" },
  });
  const testing = await import("@testing-library/react");
  try {
    const Chat = await loadChat();
    testing.render(createElement(Chat, { botId }));
    const approve = await testing.screen.findByRole("button", {
      name: "Approve",
    });
    expect(
      testing.screen.queryByRole("button", { name: "Allow once" }),
    ).toBeNull();
    approve.click();
    await testing.waitFor(() => {
      expect(
        requestParams(harness.requests, "pending.answer").length,
      ).toBeGreaterThan(0);
    });
    const params = requestParams(harness.requests, "pending.answer").at(-1);
    expect(params?.answer).toBe("approve");
    expect(params).not.toHaveProperty("option_id");
  } finally {
    testing.cleanup();
    harness.stop();
  }
});
