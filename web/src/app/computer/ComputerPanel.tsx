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
  const [snapshotError, setSnapshotError] = useState<string | null>(null);
  const [stream, setStream] = useState<MediaStream | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [loaded, setLoaded] = useState(false);
  const sessionRef = useRef<string | null>(null);
  const openEpochRef = useRef(0);

  const closeHostSession = useCallback(
    async (target: string) => {
      const close = () => host.call("screen.close", { session_id: target });
      // A failing video link rejects the first call; the retry goes over the WebSocket.
      // Never stop the bot here: closing a view must not cancel its work.
      await close().catch(close);
    },
    [host],
  );

  const resetView = useCallback(() => {
    sessionRef.current = null;
    setExpanded(false);
    setSessionId(null);
    setControl(false);
    setStream(null);
  }, []);

  useEffect(
    () => () => {
      openEpochRef.current += 1;
      const active = sessionRef.current;
      sessionRef.current = null;
      if (active !== null) {
        void closeHostSession(active).catch(() => undefined);
      }
    },
    [closeHostSession],
  );

  const initialSourceRef = useRef(initialSource);
  initialSourceRef.current = initialSource;
  useEffect(() => {
    let alive = true;
    host.call("screen.sources", { bot_id: botId }).then(
      (result) => {
        if (!alive) return;
        const list = Array.isArray(result.sources) ? result.sources : [];
        setSources(list);
        setSource((current) => {
          const wanted = initialSourceRef.current ?? current;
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
  }, [host, botId]);

  useEffect(
    () =>
      host.onEvent((event) => {
        if (event.k === "computer.action" && event.d.bot_id === botId) {
          setActivity(activityOf(event.d));
        }
        // Another client stopped the bot, or the host lost the capture.
        if (
          event.k === "screen.session" &&
          event.d.open === false &&
          sessionRef.current !== null &&
          event.d.session_id === sessionRef.current
        ) {
          openEpochRef.current += 1;
          resetView();
          setBusy(false);
          setError("The screen view ended. Expand to view it again.");
        }
      }),
    [host, botId, resetView],
  );

  useEffect(() => {
    if (host.onScreenVideo === undefined) return;
    return host.onScreenVideo((next) => {
      const active = sessionRef.current;
      if (next === null && active !== null) {
        // The host ends the session with the video link, so the user has no control now.
        openEpochRef.current += 1;
        resetView();
        setBusy(false);
        setError("The screen video was disconnected. Expand to view it again.");
        void closeHostSession(active).catch(() => undefined);
        return;
      }
      if (expanded) setStream(next);
    });
  }, [host, expanded, closeHostSession, resetView]);

  useEffect(() => {
    if (host.onStatus === undefined) return;
    return host.onStatus((next) => {
      if (next === "connected") return;
      openEpochRef.current += 1;
      setBusy(false);
      resetView();
    });
  }, [host, resetView]);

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
    let timer: ReturnType<typeof setTimeout> | undefined;
    const load = async () => {
      try {
        const result = await host.call("screen.snapshot", {
          bot_id: botId,
          source,
        });
        if (!stopped) {
          setThumbnail(`data:${result.mime};base64,${result.data}`);
          setSnapshotError(null);
        }
      } catch (reason) {
        if (!stopped) {
          setThumbnail(null);
          setSnapshotError(
            messageOf(reason, "Could not capture the screen preview."),
          );
        }
      }
      if (!stopped) {
        timer = setTimeout(() => void load(), Math.max(10, pollMs));
      }
    };
    void load();
    return () => {
      stopped = true;
      if (timer !== undefined) clearTimeout(timer);
    };
  }, [expanded, loaded, info, source, botId, host, pollMs]);

  const openView = useCallback(
    async (chosen: ScreenSourceName) => {
      const epoch = openEpochRef.current + 1;
      openEpochRef.current = epoch;
      setError(null);
      setBusy(true);
      try {
        await host.enableScreenVideo?.();
        if (openEpochRef.current !== epoch) return;
        const opened = await host.call("screen.open", {
          bot_id: botId,
          source: chosen,
          mode: "view",
        });
        if (openEpochRef.current !== epoch) {
          await closeHostSession(opened.session_id).catch(() => undefined);
          return;
        }
        sessionRef.current = opened.session_id;
        setSessionId(opened.session_id);
        setExpanded(true);
        setSnapshotError(null);
      } catch (reason) {
        if (openEpochRef.current !== epoch) return;
        sessionRef.current = null;
        setExpanded(false);
        setSessionId(null);
        setError(messageOf(reason, "Could not start the screen view."));
      } finally {
        if (openEpochRef.current === epoch) setBusy(false);
      }
    },
    [closeHostSession, host, botId],
  );

  const closeView = useCallback(async (): Promise<boolean> => {
    const active = sessionId;
    openEpochRef.current += 1;
    setError(null);
    if (active !== null) {
      setBusy(true);
      const epoch = openEpochRef.current;
      sessionRef.current = null;
      try {
        await closeHostSession(active);
      } catch (reason) {
        // A disconnect in the meantime has already reset the view.
        if (openEpochRef.current !== epoch) return true;
        sessionRef.current = active;
        setError(messageOf(reason, "Could not close the screen view."));
        return false;
      } finally {
        setBusy(false);
      }
    } else {
      setBusy(false);
    }
    resetView();
    return true;
  }, [closeHostSession, resetView, sessionId]);

  const previousInitial = useRef(initialSource);
  useEffect(() => {
    const previous = previousInitial.current;
    if (initialSource === undefined || initialSource === previous) return;
    openEpochRef.current += 1;
    setBusy(false);
    if (expanded) {
      let cancelled = false;
      void closeView().then((closed) => {
        if (cancelled || !closed || initialSource === undefined) return;
        previousInitial.current = initialSource;
        setSource(initialSource);
        setThumbnail(null);
        setSnapshotError(null);
        setControl(false);
        setError(null);
      });
      return () => {
        cancelled = true;
      };
    }
    previousInitial.current = initialSource;
    if (sources.some((item) => item.source === initialSource)) {
      setSource(initialSource);
    }
    setThumbnail(null);
    setSnapshotError(null);
    setControl(false);
    setError(null);
  }, [closeView, expanded, initialSource, sources]);

  const selectSource = useCallback(
    async (next: ScreenSourceName) => {
      if (next === source) return;
      openEpochRef.current += 1;
      setBusy(false);
      if (expanded) {
        const closed = await closeView();
        if (!closed) return;
      }
      setSource(next);
      setThumbnail(null);
      setSnapshotError(null);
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
    openEpochRef.current += 1;
    setBusy(true);
    setError(null);
    // The host ends the view as part of the stop; that is not a lost view.
    sessionRef.current = null;
    try {
      await host.call("screen.stop_bot", {
        bot_id: botId,
        ...(sessionId === null ? {} : { session_id: sessionId }),
      });
      setActivity(null);
      resetView();
    } catch (reason) {
      // The host ends the view before it reports that a turn could not be stopped.
      if (sessionId !== null) {
        void closeHostSession(sessionId).catch(() => undefined);
      }
      resetView();
      setError(messageOf(reason, "Could not stop the bot."));
    } finally {
      setBusy(false);
    }
  }, [botId, closeHostSession, host, resetView, sessionId]);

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
      <SourceSwitch
        sources={sources}
        source={source}
        onSelect={(next) => void selectSource(next)}
      />
      {error === null && snapshotError === null ? null : (
        <p role="alert">{error ?? snapshotError}</p>
      )}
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
            error === null && snapshotError === null ? (
              <p className="text-zinc-400">Loading thumbnail…</p>
            ) : null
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
