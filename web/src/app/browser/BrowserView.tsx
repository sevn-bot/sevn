import { useCallback, useEffect, useRef, useState } from "react";
import { AssistBanner } from "./AssistBanner.tsx";

/** One screencast frame (plan 0060 D5): a JPEG and the page size in CSS pixels. */
export type BrowserFrame = {
  data: Uint8Array;
  width: number;
  height: number;
  seq: number;
};

/** One input event in page coordinates (CSS pixels), as `browser.input` takes it. */
export type BrowserInput =
  | { type: "move"; x: number; y: number }
  | { type: "click"; x: number; y: number }
  | { type: "scroll"; x: number; y: number; dx: number; dy: number }
  | { type: "key"; key: string }
  | { type: "text"; text: string };

export type BrowserAssist = { assist_id: string; reason: string };

const MOVE_INTERVAL_MS = 50;

/**
 * A bot's live browser (plan 0060 D5, D6). Frames come from `subscribe`; input goes
 * out through `sendInput` only after "Take control". With an assist, "Done" ends it
 * and gives control back to the bot.
 */
export function BrowserView({
  botId,
  subscribe,
  sendInput,
  done,
  assist,
}: {
  botId: string;
  subscribe: (onFrame: (frame: BrowserFrame) => void) => () => void;
  sendInput: (event: BrowserInput) => unknown;
  done: (assistId: string) => Promise<unknown>;
  assist?: BrowserAssist;
}) {
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const size = useRef({ width: 0, height: 0 });
  const lastMove = useRef(0);
  const [hasFrame, setHasFrame] = useState(false);
  const [control, setControl] = useState(false);
  const [finished, setFinished] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let disposed = false;
    let drawing = false;
    let next: BrowserFrame | null = null;

    async function draw(): Promise<void> {
      drawing = true;
      try {
        while (next !== null && !disposed) {
          const frame = next;
          next = null;
          const bitmap = await createImageBitmap(
            new Blob([frame.data.slice()], { type: "image/jpeg" }),
          );
          const canvas = canvasRef.current;
          if (disposed || canvas === null) {
            bitmap.close();
            return;
          }
          canvas.width = bitmap.width;
          canvas.height = bitmap.height;
          canvas.getContext("2d")?.drawImage(bitmap, 0, 0);
          bitmap.close();
          size.current = {
            width: frame.width || bitmap.width,
            height: frame.height || bitmap.height,
          };
          setHasFrame(true);
        }
      } catch {
        // A frame that does not decode is skipped; the next one replaces it.
      } finally {
        drawing = false;
      }
    }

    const unsubscribe = subscribe((frame) => {
      // Latest wins: while one frame decodes, a newer one replaces the queued one.
      next = frame;
      if (!drawing) void draw();
    });
    return () => {
      disposed = true;
      unsubscribe();
    };
  }, [subscribe]);

  const send = useCallback(
    (event: BrowserInput) => {
      try {
        const sent = sendInput(event);
        if (sent instanceof Promise) {
          sent.catch((reason: unknown) =>
            setError(
              reason instanceof Error
                ? reason.message
                : "The browser did not take the input.",
            ),
          );
        }
      } catch (reason) {
        setError(
          reason instanceof Error
            ? reason.message
            : "The browser did not take the input.",
        );
      }
    },
    [sendInput],
  );

  function point(clientX: number, clientY: number): { x: number; y: number } {
    const canvas = canvasRef.current;
    if (canvas === null) return { x: 0, y: 0 };
    const rect = canvas.getBoundingClientRect();
    const width = size.current.width || canvas.width;
    const height = size.current.height || canvas.height;
    const x = rect.width > 0 ? ((clientX - rect.left) / rect.width) * width : 0;
    const y =
      rect.height > 0 ? ((clientY - rect.top) / rect.height) * height : 0;
    return { x: Math.round(x), y: Math.round(y) };
  }

  const pending = assist !== undefined && assist.assist_id !== finished;

  async function finish(): Promise<void> {
    if (assist === undefined) return;
    setBusy(true);
    try {
      await done(assist.assist_id);
      setFinished(assist.assist_id);
      setControl(false);
      setError(null);
    } catch (reason) {
      setError(
        reason instanceof Error ? reason.message : "Could not end the assist.",
      );
    } finally {
      setBusy(false);
    }
  }

  return (
    <section aria-label="Browser view" data-bot={botId} className="space-y-2">
      {pending ? (
        <AssistBanner
          reason={assist.reason}
          busy={busy}
          onDone={() => void finish()}
        />
      ) : null}
      <div className="flex items-center gap-3">
        <button
          type="button"
          aria-pressed={control}
          onClick={() => {
            setControl(!control);
            setError(null);
            if (!control) canvasRef.current?.focus();
          }}
        >
          {control ? "Release control" : "Take control"}
        </button>
        {hasFrame ? null : (
          <span className="text-zinc-400">
            The bot's browser is not showing a page.
          </span>
        )}
      </div>
      {error === null ? null : <p role="alert">{error}</p>}
      <canvas
        ref={canvasRef}
        aria-label="Bot browser screen"
        tabIndex={0}
        className="w-full rounded border"
        data-control={control ? "on" : "off"}
        onClick={(event) => {
          if (!control) return;
          send({ type: "click", ...point(event.clientX, event.clientY) });
        }}
        onMouseMove={(event) => {
          if (!control) return;
          const now = Date.now();
          if (now - lastMove.current < MOVE_INTERVAL_MS) return;
          lastMove.current = now;
          send({ type: "move", ...point(event.clientX, event.clientY) });
        }}
        onWheel={(event) => {
          if (!control) return;
          send({
            type: "scroll",
            ...point(event.clientX, event.clientY),
            dx: Math.round(event.deltaX),
            dy: Math.round(event.deltaY),
          });
        }}
        onKeyDown={(event) => {
          if (!control || event.metaKey || event.ctrlKey) return;
          event.preventDefault();
          send({ type: "key", key: event.key });
        }}
        onPaste={(event) => {
          if (!control) return;
          const text = event.clipboardData.getData("text/plain");
          if (text === "") return;
          event.preventDefault();
          send({ type: "text", text });
        }}
      />
    </section>
  );
}
