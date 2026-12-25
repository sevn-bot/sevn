import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type {
  ScreenSourceInfo,
  ScreenSourceName,
} from "../../client/connection.ts";
import { useHostClient } from "../../client/hooks.ts";
import { BrowserTab } from "../browser/BrowserTab.tsx";
import { type BotActivity, BotActivityOverlay } from "./BotActivityOverlay.tsx";
import { ControlLayer } from "./ControlLayer.tsx";
import { ScreenView } from "./ScreenView.tsx";
import { SourceSwitch } from "./SourceSwitch.tsx";

function messageOf(error: unknown, fallback: string): string {
  return error instanceof Error && error.message !== ""
    ? error.message
    : fallback;
}

function activityOf(data: Record<string, unknown>): BotActivity {
  const text = (key: string) =>
    typeof data[key] === "string" ? (data[key] as string) : "";
  return {
    actionId: typeof data.action_id === "string" ? data.action_id : undefined,
    agentId: typeof data.agent_id === "string" ? data.agent_id : undefined,
    tool: text("tool"),
    targetApp: text("target_app"),
    targetWindow: text("target_window"),
    status: text("result_status"),
  };
}

/**
 * The right panel's Computer tab (plan 0075 D7, D8): sources, 1 fps JPEG
 * thumbnail while collapsed, live video on Expand, Take control with normalized
 * input, bot activity with Stop bot, and the permissions guide.
 */
export function ComputerPanel({
  botId,
  initialSource,
  pollMs = 1000,
}: {
  botId: string;
  initialSource?: ScreenSourceName;
  pollMs?: number;
}) {
  const host = useHostClient();
  const [sources, setSources] = useState<ScreenSourceInfo[]>([]);
  const [source, setSource] = useState<ScreenSourceName | undefined>(
    initialSource,
  );
  const [expanded, setExpanded] = useState(false);
  const [sessionId, setSessionId] = useState<string | null>(null);
  const [control, setControl] = useState(false);
  const [activity, setActivity] = useState<BotActivity | null>(null);
  const [thumbnail, setThumbnail] = useState<string | null>(null);
  const [stream, setStream] = useState<MediaStream | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [loaded, setLoaded] = useState(false);
  const sessionRef = useRef<string | null>(null);

  useEffect(() => {
    sessionRef.current = sessionId;
  }, [sessionId]);

  useEffect(
    () => () => {
      const active = sessionRef.current;
      if (active !== null) {
        void host
          .call("screen.close", { session_id: active })
          .catch(() => undefined);
      }
    },
    [host],
  );

  useEffect(() => {
    let alive = true;
    host.call("screen.sources", { bot_id: botId }).then(
      (result) => {
        if (!alive) return;
        const list = Array.isArray(result.sources) ? result.sources : [];
        setSources(list);
        setSource((current) => {
          const wanted = initialSource ?? current;
          if (
            wanted !== undefined &&
            list.some((item) => item.source === wanted)
          ) {
            return wanted;
          }
          return list[0]?.source;
        });
        setLoaded(true);
      },
      (reason: unknown) => {
        if (!alive) return;
        setError(messageOf(reason, "Could not list screen sources."));
        setLoaded(true);
      },
    );
    return () => {
      alive = false;
    };
  }, [host, botId, initialSource]);

  useEffect(
    () =>
      host.onEvent((event) => {
        if (event.k === "computer.action" && event.d.bot_id === botId) {
          setActivity(activityOf(event.d));
        }
      }),
    [host, botId],
  );

  useEffect(() => {
    if (host.onScreenVideo === undefined) return;
    return host.onScreenVideo((next) => {
      if (expanded) setStream(next);
    });
  }, [host, expanded]);

  const info = useMemo(
    () => sources.find((item) => item.source === source),
    [sources, source],
  );

  useEffect(() => {
    if (
      expanded ||
      loaded === false ||
      info === undefined ||
      !info.available ||
      source === undefined ||
      source === "browser"
    ) {
      return;
    }
    let stopped = false;
    const load = () => {
      host.call("screen.snapshot", { bot_id: botId, source }).then(
        (result) => {
          if (!stopped) {
            setThumbnail(`data:${result.mime};base64,${result.data}`);
          }
        },
        () => undefined,
      );
    };
    load();
    const timer = setInterval(load, Math.max(10, pollMs));
    return () => {
      stopped = true;
      clearInterval(timer);
    };
  }, [expanded, loaded, info, source, botId, host, pollMs]);

  const openView = useCallback(
    async (chosen: ScreenSourceName) => {
      setError(null);
      setBusy(true);
      try {
        try {
          await host.enableScreenVideo?.();
        } catch {
          // The view can still open over the WebSocket; video needs the link.
        }
        const opened = await host.call("screen.open", {
          bot_id: botId,
          source: chosen,
          mode: "view",
        });
        setSessionId(opened.session_id);
        setExpanded(true);
      } catch (reason) {
        setExpanded(false);
        setSessionId(null);
        setError(messageOf(reason, "Could not start the screen view."));
      } finally {
        setBusy(false);
      }
    },
    [host, botId],
  );

  const closeView = useCallback(async () => {
    const active = sessionId;
    setExpanded(false);
    setSessionId(null);
    setControl(false);
    setStream(null);
    if (active === null) return;
    try {
      await host.call("screen.close", { session_id: active });
    } catch {
      // The view is already gone locally; the host expires it with the session.
    }
  }, [host, sessionId]);

  const previousInitial = useRef(initialSource);
  useEffect(() => {
    const previous = previousInitial.current;
    previousInitial.current = initialSource;
    if (initialSource === previous) return;
    if (expanded) void closeView();
  }, [closeView, expanded, initialSource]);

  const selectSource = useCallback(
    (next: ScreenSourceName) => {
      if (next === source) return;
      if (expanded) void closeView();
      setSource(next);
      setThumbnail(null);
      setControl(false);
      setError(null);
    },
    [closeView, expanded, source],
  );

  const toggleControl = useCallback(async () => {
    if (sessionId === null) return;
    setError(null);
    const next = !control;
    try {
      const result = await host.call("screen.control", {
        session_id: sessionId,
        on: next,
      });
      setControl(result.control);
    } catch (reason) {
      setError(messageOf(reason, "Could not change screen control."));
    }
  }, [control, host, sessionId]);

  const sendInput = useCallback(
    async (event: Record<string, unknown>) => {
      if (sessionId === null || !control) return;
      try {
        await host.call("screen.input", { session_id: sessionId, event });
      } catch (reason) {
        setError(messageOf(reason, "The screen did not take the input."));
      }
    },
    [control, host, sessionId],
  );

  const stopBot = useCallback(async () => {
    setBusy(true);
    setError(null);
    try {
      await host.call("screen.stop_bot", {
        bot_id: botId,
        ...(sessionId === null ? {} : { session_id: sessionId }),
      });
      setActivity(null);
      setExpanded(false);
      setSessionId(null);
      setControl(false);
      setStream(null);
    } catch (reason) {
      setError(messageOf(reason, "Could not stop the bot."));
    } finally {
      setBusy(false);
    }
  }, [botId, host, sessionId]);

  const permissions =
    info !== undefined && !info.available ? (
      <section
        aria-label={
          info.status === "needs_permission"
            ? "Permissions needed"
            : "Source unavailable"
        }
        className="space-y-1 text-sm"
      >
        <p>
          {info.status === "needs_permission"
            ? `${info.reason ?? "Screen Recording permission is needed."} Open System Settings → Privacy & Security → Screen Recording and turn on sevn.`
            : (info.reason ?? "This source is unavailable.")}
        </p>
      </section>
    ) : null;

  return (
    <section aria-label="Computer panel" className="space-y-3 text-sm">
      <SourceSwitch sources={sources} source={source} onSelect={selectSource} />
      {error === null ? null : <p role="alert">{error}</p>}
      {permissions}
      {info?.available && source === "browser" ? (
        <BrowserTab botId={botId} />
      ) : null}
      {info?.available && source !== "browser" ? (
        <>
          <div className="flex items-center gap-2">
            <button
              type="button"
              disabled={busy}
              onClick={() => {
                if (expanded) void closeView();
                else if (source !== undefined) void openView(source);
              }}
            >
              {expanded ? "Collapse" : "Expand"}
            </button>
            {expanded && info.control ? (
              <button type="button" onClick={() => void toggleControl()}>
                {control ? "Release control" : "Take control"}
              </button>
            ) : null}
            {expanded && !info.control ? (
              <span className="text-zinc-400">
                Control is unavailable for this source.
              </span>
            ) : null}
          </div>
          {expanded ? (
            <ControlLayer
              enabled={control}
              onInput={(event) => void sendInput(event)}
            >
              <ScreenView stream={stream} />
            </ControlLayer>
          ) : thumbnail === null ? (
            <p className="text-zinc-400">Loading thumbnail…</p>
          ) : (
            <img
              alt="Screen thumbnail"
              className="w-full rounded border"
              src={thumbnail}
            />
          )}
        </>
      ) : null}
      {activity === null ? null : (
        <BotActivityOverlay
          activity={activity}
          busy={busy}
          onStop={() => void stopBot()}
        />
      )}
    </section>
  );
}
