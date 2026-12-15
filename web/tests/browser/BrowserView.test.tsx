/**
 * Plan 0060 D5/D6 (W3): the live browser view.
 *
 * `BrowserView` (web/src/app/browser/BrowserView.tsx) takes injected functions so
 * tests drive it without a host:
 *   subscribe(onFrame) -> unsubscribe   frames: { data: Uint8Array (JPEG), width, height, seq }
 *   sendInput(event)                    events: move | click | scroll | key | text, frame coords
 *   done(assistId)                      ends an assist (`browser.assist.done`)
 *   assist?: { assist_id, reason }      renders the AssistBanner
 * Input is sent only after "Take control"; "Done" ends the assist and the control.
 */
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
} from "@testing-library/react";
import { afterEach, beforeEach, expect, vi } from "vitest";
import { red } from "../support/red.ts";

type Frame = { data: Uint8Array; width: number; height: number; seq: number };
type FrameHandler = (frame: Frame) => void;

const path = "../../src/app/browser/BrowserView.tsx";
const drawImage = vi.fn();
const bitmap = { width: 1280, height: 800, close: vi.fn() };

beforeEach(() => {
  drawImage.mockReset();
  vi.stubGlobal(
    "createImageBitmap",
    vi.fn(async () => bitmap),
  );
  vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockImplementation(
    () =>
      ({
        drawImage,
        clearRect: vi.fn(),
      }) as unknown as CanvasRenderingContext2D,
  );
  vi.spyOn(
    HTMLCanvasElement.prototype,
    "getBoundingClientRect",
  ).mockReturnValue({
    left: 0,
    top: 0,
    right: 640,
    bottom: 400,
    width: 640,
    height: 400,
    x: 0,
    y: 0,
    toJSON: () => ({}),
  });
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

function frameSource(): {
  subscribe: (handler: FrameHandler) => () => void;
  push: (frame: Frame) => void;
  unsubscribed: () => boolean;
} {
  let current: FrameHandler | undefined;
  let closed = false;
  return {
    subscribe: (handler) => {
      current = handler;
      return () => {
        closed = true;
        current = undefined;
      };
    },
    push: (frame) => current?.(frame),
    unsubscribed: () => closed,
  };
}

const jpeg = new Uint8Array([0xff, 0xd8, 0xff, 0xe0, 0x00, 0x10]);

function canvas(): HTMLCanvasElement {
  const region = screen.getByRole("region", { name: "Browser view" });
  const found = region.querySelector("canvas");
  if (found === null) throw new Error("no canvas in the browser view");
  return found;
}

red("W3")("browser view renders frames", async () => {
  const { BrowserView } = await import(path);
  const source = frameSource();
  const view = render(
    <BrowserView
      botId="bot_a"
      subscribe={source.subscribe}
      sendInput={vi.fn()}
      done={vi.fn()}
    />,
  );
  await act(async () => {
    source.push({ data: jpeg, width: 1280, height: 800, seq: 1 });
  });
  await vi.waitFor(() => expect(drawImage).toHaveBeenCalled());
  const blob = vi.mocked(createImageBitmap).mock.calls[0]?.[0] as Blob;
  expect(blob.type).toBe("image/jpeg");
  expect(drawImage.mock.calls[0]?.[0]).toBe(bitmap);
  expect(canvas().width).toBe(1280);
  expect(canvas().height).toBe(800);
  view.unmount();
  expect(source.unsubscribed()).toBe(true);
});

red("W3")("interactive mode sends input", async () => {
  const { BrowserView } = await import(path);
  const source = frameSource();
  const sendInput = vi.fn();
  render(
    <BrowserView
      botId="bot_a"
      subscribe={source.subscribe}
      sendInput={sendInput}
      done={vi.fn()}
    />,
  );
  await act(async () => {
    source.push({ data: jpeg, width: 1280, height: 800, seq: 1 });
  });
  fireEvent.click(canvas(), { clientX: 100, clientY: 50 });
  fireEvent.keyDown(canvas(), { key: "Enter" });
  expect(sendInput).not.toHaveBeenCalled();

  fireEvent.click(screen.getByRole("button", { name: "Take control" }));
  fireEvent.click(canvas(), { clientX: 100, clientY: 50 });
  await vi.waitFor(() =>
    expect(sendInput).toHaveBeenCalledWith(
      expect.objectContaining({ type: "click", x: 200, y: 100 }),
    ),
  );
  fireEvent.keyDown(canvas(), { key: "Enter" });
  await vi.waitFor(() =>
    expect(sendInput).toHaveBeenCalledWith(
      expect.objectContaining({ type: "key", key: "Enter" }),
    ),
  );
});

red("W3")("Done ends assist", async () => {
  const { BrowserView } = await import(path);
  const source = frameSource();
  const sendInput = vi.fn();
  const done = vi.fn().mockResolvedValue({ done: true });
  render(
    <BrowserView
      botId="bot_a"
      subscribe={source.subscribe}
      sendInput={sendInput}
      done={done}
      assist={{ assist_id: "asst_1", reason: "Solve the CAPTCHA" }}
    />,
  );
  expect(screen.getByText(/Solve the CAPTCHA/)).toBeTruthy();
  await act(async () => {
    source.push({ data: jpeg, width: 1280, height: 800, seq: 1 });
  });
  fireEvent.click(screen.getByRole("button", { name: "Take control" }));
  fireEvent.click(screen.getByRole("button", { name: "Done" }));
  await vi.waitFor(() => expect(done).toHaveBeenCalledWith("asst_1"));
  await vi.waitFor(() =>
    expect(screen.queryByRole("button", { name: "Done" })).toBeNull(),
  );
  sendInput.mockClear();
  fireEvent.click(canvas(), { clientX: 10, clientY: 10 });
  expect(sendInput).not.toHaveBeenCalled();
});
