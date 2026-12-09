import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { afterEach, expect, vi } from "vitest";
import { red } from "../support/red.ts";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

const recorderPath = "../../src/app/voice/PushToTalk.tsx";
const playerPath = "../../src/app/voice/Player.tsx";
const notifyPath = "../../src/app/notify.ts";
const run = red("W5");

run("push-to-talk sends Opus and shows the transcript", async () => {
  const { PushToTalk } = await import(recorderPath);
  const stop = vi.fn();
  const request = vi.fn().mockResolvedValue({ getTracks: () => [{ stop }] });
  vi.stubGlobal("navigator", { mediaDevices: { getUserMedia: request } });
  const audio = new Blob(["audio"], { type: "audio/webm;codecs=opus" });
  class Recorder extends EventTarget {
    static isTypeSupported = () => true;
    mimeType = audio.type;
    start(): void {}
    stop(): void {
      const event = new Event("dataavailable");
      Object.defineProperty(event, "data", { value: audio });
      this.dispatchEvent(event);
      this.dispatchEvent(new Event("stop"));
    }
  }
  vi.stubGlobal("MediaRecorder", Recorder);
  const transcribe = vi
    .fn()
    .mockResolvedValue({ text: "Recorded transcript", job_id: "job_fixture" });
  render(<PushToTalk enabled botId="bot_fixture" transcribe={transcribe} />);
  fireEvent.click(
    screen.getByRole("button", { name: /start recording|push.to.talk/i }),
  );
  fireEvent.click(
    await screen.findByRole("button", { name: /stop recording/i }),
  );
  await waitFor(() =>
    expect(transcribe).toHaveBeenCalledWith("bot_fixture", audio),
  );
  expect(await screen.findByText("Recorded transcript")).toBeTruthy();
  expect(stop).toHaveBeenCalled();
});

run("missing input device displays mic unavailable", async () => {
  const { PushToTalk } = await import(recorderPath);
  const getUserMedia = vi
    .fn()
    .mockRejectedValue(new DOMException("No microphone", "NotFoundError"));
  vi.stubGlobal("navigator", { mediaDevices: { getUserMedia } });
  const transcribe = vi.fn();
  render(<PushToTalk enabled botId="bot_fixture" transcribe={transcribe} />);
  fireEvent.click(
    screen.getByRole("button", { name: /start recording|push.to.talk/i }),
  );
  expect(await screen.findByText(/microphone unavailable/i)).toBeTruthy();
  expect(transcribe).not.toHaveBeenCalled();
});

run("player plays reply audio", async () => {
  const { Player } = await import(playerPath);
  const play = vi
    .spyOn(HTMLMediaElement.prototype, "play")
    .mockResolvedValue(undefined);
  const speak = vi
    .fn()
    .mockResolvedValue(new Blob(["OggS"], { type: "audio/ogg;codecs=opus" }));
  vi.stubGlobal(
    "URL",
    Object.assign(class extends URL {}, {
      createObjectURL: vi.fn().mockReturnValue("blob:test-audio"),
      revokeObjectURL: vi.fn(),
    }),
  );
  render(<Player messageId="msg_fixture" speak={speak} />);
  fireEvent.click(screen.getByRole("button", { name: /play reply/i }));
  await waitFor(() => expect(play).toHaveBeenCalled());
  expect(speak).toHaveBeenCalledWith("msg_fixture");
});

run("notification permission prompt and urgent delivery", async () => {
  const { requestNotificationPermission, showNotification } = await import(
    notifyPath
  );
  const notification = vi.fn();
  const ask = vi.fn().mockImplementation(async () => {
    NotificationStub.permission = "granted";
    return "granted";
  });
  class NotificationStub {
    static permission = "default";
    static requestPermission = ask;
    constructor(title: string, options: NotificationOptions) {
      notification(title, options);
    }
  }
  vi.stubGlobal("Notification", NotificationStub);
  expect(await requestNotificationPermission()).toBe("granted");
  expect(ask).toHaveBeenCalledOnce();
  showNotification({
    title: "Changes",
    body: "A new reply arrived.",
    priority: "urgent",
  });
  expect(notification).toHaveBeenCalledWith("Changes", {
    body: "A new reply arrived.",
    requireInteraction: true,
  });
});
