import { readFileSync } from "node:fs";
import { expect, test } from "@playwright/test";
import { statePath } from "./global-setup.ts";

// Plan 0075 W4.1: on a dev host with the test-pattern screen source, Chromium
// renders video frames from the WebRTC video track.
test("computer panel shows test-pattern video frames", async ({ page }) => {
  const { baseURL, token } = JSON.parse(readFileSync(statePath, "utf8")) as {
    baseURL: string;
    token: string;
  };
  await page.goto(`${baseURL}/auth/login?token=${encodeURIComponent(token)}`);
  await page.goto(baseURL);
  await page.getByRole("button", { name: "Create bot" }).click();
  await page
    .getByRole("textbox", { name: "Name", exact: true })
    .fill("Screen viewer");
  await page.getByRole("button", { name: "Create", exact: true }).click();
  await expect(page.getByRole("textbox", { name: "Message" })).toBeVisible();
  const toggle = page.getByRole("button", {
    name: /^(Open|Close) right panel$/,
  });
  if ((await toggle.getAttribute("aria-expanded")) === "false") {
    await toggle.click();
  }
  const panel = page.getByRole("complementary", { name: "Right panel" });
  await panel.getByRole("tab", { name: "Computer" }).click();
  await panel.getByRole("button", { name: "Expand" }).click();
  const video = panel.getByLabel("Live screen");
  await expect(video).toBeVisible();
  await page.waitForFunction(
    () => {
      const element = document.querySelector("video");
      return element !== null && element.readyState >= 2;
    },
    undefined,
    { timeout: 20_000 },
  );
  const frames = await page.evaluate(
    () =>
      new Promise<number>((resolve) => {
        const element = document.querySelector("video") as
          | (HTMLVideoElement & {
              requestVideoFrameCallback?: (callback: () => void) => number;
            })
          | null;
        if (element === null) {
          resolve(0);
          return;
        }
        let count = 0;
        const onFrame = () => {
          count += 1;
          if (count >= 2) {
            resolve(count);
            return;
          }
          element.requestVideoFrameCallback?.(onFrame);
        };
        if (element.requestVideoFrameCallback !== undefined) {
          element.requestVideoFrameCallback(onFrame);
        } else {
          resolve(0);
        }
        setTimeout(() => resolve(count), 5000);
      }),
  );
  expect(frames).toBeGreaterThanOrEqual(2);
});

// Plan 0075 D4/D7: keyboard and paste reach the host over the control surface.
// The init script records the exact host-bound screen.input requests at the
// WebRTC/WebSocket transport and acknowledges them, so the dev test does not
// inject synthetic OS input into the machine running it.
test("computer control sends typed keys and paste to the host", async ({
  page,
  context,
}) => {
  const { baseURL, token } = JSON.parse(readFileSync(statePath, "utf8")) as {
    baseURL: string;
    token: string;
  };
  await context
    .grantPermissions(["clipboard-read", "clipboard-write"], {
      origin: baseURL,
    })
    .catch(() => undefined);
  await page.addInitScript(() => {
    const received: Array<{
      session_id: string;
      event: Record<string, unknown>;
    }> = [];
    (
      window as unknown as {
        __hostReceivedInputs: typeof received;
      }
    ).__hostReceivedInputs = received;
    const intercept = (
      data: unknown,
      reply: (message: string) => void,
    ): boolean => {
      if (typeof data !== "string") return false;
      try {
        const frame = JSON.parse(data) as {
          t?: string;
          id?: string | number;
          m?: string;
          p?: Record<string, unknown>;
        };
        if (frame.t !== "req" || frame.m !== "screen.input") return false;
        const params = frame.p ?? {};
        if (
          typeof params.session_id === "string" &&
          params.event !== null &&
          typeof params.event === "object"
        ) {
          received.push({
            session_id: params.session_id,
            event: params.event as Record<string, unknown>,
          });
        }
        queueMicrotask(() =>
          reply(JSON.stringify({ t: "res", id: frame.id, r: { ok: true } })),
        );
        return true;
      } catch {
        return false;
      }
    };
    const wsSend = WebSocket.prototype.send;
    WebSocket.prototype.send = function (
      this: WebSocket,
      data: string | ArrayBufferLike | Blob | ArrayBufferView,
    ) {
      if (
        intercept(data, (message) =>
          this.dispatchEvent(new MessageEvent("message", { data: message })),
        )
      ) {
        return;
      }
      return wsSend.call(this, data);
    };
    if (typeof RTCDataChannel !== "undefined") {
      const dcSend = RTCDataChannel.prototype.send;
      RTCDataChannel.prototype.send = function (
        this: RTCDataChannel,
        data: string | ArrayBufferLike | Blob | ArrayBufferView,
      ) {
        if (
          intercept(data, (message) =>
            this.dispatchEvent(new MessageEvent("message", { data: message })),
          )
        ) {
          return;
        }
        return dcSend.call(this, data);
      };
    }
  });

  await page.goto(`${baseURL}/auth/login?token=${encodeURIComponent(token)}`);
  await page.goto(baseURL);
  await page.getByRole("button", { name: "Create bot" }).click();
  await page
    .getByRole("textbox", { name: "Name", exact: true })
    .fill("Control viewer");
  await page.getByRole("button", { name: "Create", exact: true }).click();
  await expect(page.getByRole("textbox", { name: "Message" })).toBeVisible();
  const toggle = page.getByRole("button", {
    name: /^(Open|Close) right panel$/,
  });
  if ((await toggle.getAttribute("aria-expanded")) === "false") {
    await toggle.click();
  }
  const panel = page.getByRole("complementary", { name: "Right panel" });
  await panel.getByRole("tab", { name: "Computer" }).click();
  await panel.getByRole("button", { name: "Expand" }).click();
  const video = panel.getByLabel("Live screen");
  await expect(video).toBeVisible();
  await panel.getByRole("button", { name: "Take control" }).click();
  await expect(
    panel.getByRole("button", { name: "Release control" }),
  ).toBeVisible();
  const surface = panel.getByLabel("Screen control");
  await expect(surface).toBeFocused();
  await video.click({ position: { x: 40, y: 40 } });
  await expect(surface).toBeFocused();
  await page.keyboard.type("abc");
  const pasted = "pasted words";
  await page.evaluate((text) => navigator.clipboard.writeText(text), pasted);
  await page.keyboard.press(
    process.platform === "darwin" ? "Meta+V" : "Control+V",
  );
  await expect
    .poll(
      async () =>
        page.evaluate(
          () =>
            (
              window as unknown as {
                __hostReceivedInputs: Array<{
                  session_id: string;
                  event: Record<string, unknown>;
                }>;
              }
            ).__hostReceivedInputs.length,
        ),
      { timeout: 10_000 },
    )
    .toBeGreaterThanOrEqual(5);
  const inputs = await page.evaluate(
    () =>
      (
        window as unknown as {
          __hostReceivedInputs: Array<{
            session_id: string;
            event: Record<string, unknown>;
          }>;
        }
      ).__hostReceivedInputs,
  );
  expect(inputs.every((item) => item.session_id.length > 0)).toBe(true);
  const events = inputs.map((item) => item.event);
  expect(events).toEqual(
    expect.arrayContaining([
      expect.objectContaining({ t: "key", key: "a" }),
      expect.objectContaining({ t: "key", key: "b" }),
      expect.objectContaining({ t: "key", key: "c" }),
      expect.objectContaining({ t: "paste", text: pasted }),
    ]),
  );
});
