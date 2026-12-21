import { useCallback, useEffect, useRef, useState } from "react";
import { useHostClient } from "../../client/hooks.ts";
import {
  type BrowserAssist,
  type BrowserFrame,
  type BrowserInput,
  BrowserView,
} from "./BrowserView.tsx";

function assistOf(data: Record<string, unknown>): BrowserAssist | null {
  const { assist_id, reason } = data;
  return typeof assist_id === "string" && typeof reason === "string"
    ? { assist_id, reason }
    : null;
}

/**
 * The right panel's Browser tab: the bot's live view through `browser.view.open`, and its
 * pending assist, kept current by the host's `browser.assist` ticks (plan 0060 D5, D6).
 */
export function BrowserTab({ botId }: { botId: string }) {
  const host = useHostClient();
  const [assist, setAssist] = useState<BrowserAssist | undefined>();
  const [generation, setGeneration] = useState(0);
  const viewId = useRef<string | null>(null);
  const priorStatus = useRef<string | null>(null);

  useEffect(() => {
    if (host.onStatus === undefined) {
      return;
    }
    return host.onStatus((next) => {
      const prior = priorStatus.current;
      priorStatus.current = next;
      if (next === "connected" && prior !== null) {
        // A reconnect gives the host a new session: the old view id is stale.
        viewId.current = null;
        setGeneration((value) => value + 1);
      }
    });
  }, [host]);

  useEffect(
    () =>
      host.onTick("browser.assist", (data) => {
        if (data.bot_id !== botId) return;
        const next = assistOf(data);
        if (data.open === true && next !== null) {
          setAssist(next);
          // The browser runs by now: reopen the view if it had nothing to show.
          if (viewId.current === null) setGeneration((value) => value + 1);
        } else {
          setAssist((current) =>
            current?.assist_id === data.assist_id ? undefined : current,
          );
        }
      }),
    [host, botId],
  );

  const subscribe = useCallback(
    (onFrame: (frame: BrowserFrame) => void) => {
      let closed = false;
      let timer: ReturnType<typeof setTimeout> | undefined;
      let retryMs = 500;
      const off =
        host.onScreencast?.((frame) => {
          if (frame.botId === botId) onFrame(frame);
        }) ?? (() => undefined);
      const open = (): void => {
        if (closed) return;
        host
          .call("browser.view.open", { bot_id: botId })
          .then((opened) => {
            if (closed) {
              if (opened.view_id !== null)
                void host
                  .call("browser.view.close", { view_id: opened.view_id })
                  .catch(() => undefined);
              return;
            }
            viewId.current = opened.view_id;
            setAssist(opened.assist ?? undefined);
            if (opened.view_id === null) {
              // The bot's browser is not running yet; check again shortly.
              timer = setTimeout(open, retryMs);
              retryMs = Math.min(retryMs * 2, 5000);
            }
          })
          .catch(() => {
            if (!closed) {
              timer = setTimeout(open, retryMs);
              retryMs = Math.min(retryMs * 2, 5000);
            }
          });
      };
      open();
      return () => {
        closed = true;
        if (timer !== undefined) clearTimeout(timer);
        off();
        const openView = viewId.current;
        viewId.current = null;
        if (openView !== null)
          void host
            .call("browser.view.close", { view_id: openView })
            .catch(() => undefined);
      };
    },
    [host, botId],
  );

  const sendInput = useCallback(
    (event: BrowserInput) =>
      host.call("browser.input", { bot_id: botId, ...event }),
    [host, botId],
  );

  const done = useCallback(
    (assistId: string) =>
      host.call("browser.assist.done", { assist_id: assistId }),
    [host],
  );

  return (
    <BrowserView
      // A new `generation` remounts the view, which reopens it once the browser runs.
      key={`${botId}:${generation}`}
      botId={botId}
      subscribe={subscribe}
      sendInput={sendInput}
      done={done}
      assist={assist}
    />
  );
}
