import { QueryClientProvider } from "@tanstack/react-query";
import { useCallback, useContext, useEffect, useState } from "react";
import type { ScreenSourceName } from "../../client/connection.ts";
import {
  createQueryClient,
  useCall,
  useHostClient,
} from "../../client/hooks.ts";
import { BrowserTab } from "../browser/BrowserTab.tsx";
import { useOpenBrowserView } from "../browser/openView.ts";
import { ComputerPanel } from "../computer/ComputerPanel.tsx";
import { ActionsTab } from "./ActionsTab.tsx";
import { DetailsTab } from "./DetailsTab.tsx";
import { FilesTab } from "./FilesTab.tsx";
import { PanelOpenContext } from "./panelOpen.ts";

const SCREEN_METHODS = [
  "screen.sources",
  "screen.open",
  "screen.control",
  "screen.close",
  "screen.snapshot",
  "screen.input",
  "screen.stop_bot",
];

export type LaneView = {
  botId: string;
  agentId: string | null;
  hostId?: string | null;
};

export function useLaneHistory({ botId, agentId }: LaneView) {
  const host = useHostClient();
  const result = useCall(
    "history.read",
    agentId ? { bot_id: botId, agent_id: agentId } : { bot_id: botId },
  );
  const refresh = result.refetch;
  useEffect(
    () =>
      host.onEvent((event) => {
        if (
          (event.k === "turn.step" || event.k === "turn.context") &&
          event.d.bot_id === botId &&
          (agentId === null || event.d.agent_id === agentId)
        )
          void refresh();
      }),
    [host, refresh, botId, agentId],
  );
  return result;
}

export function RightPanel(props: LaneView) {
  const [client] = useState(createQueryClient);
  return (
    <QueryClientProvider client={client}>
      <Inspector {...props} />
    </QueryClientProvider>
  );
}

function Inspector({ botId, agentId, hostId }: LaneView) {
  const [selected, setTab] = useState<
    "Details" | "Library" | "Computer" | "Browser"
  >("Details");
  const [computerSource, setComputerSource] = useState<
    ScreenSourceName | undefined
  >();
  const [computerRequest, setComputerRequest] = useState(0);
  useOpenBrowserView(
    useCallback((source?: ScreenSourceName) => {
      setTab("Computer");
      setComputerSource(source ?? "browser");
      setComputerRequest((value) => value + 1);
    }, []),
  );
  const panelOpen = useContext(PanelOpenContext);
  const host = useHostClient();
  const history = useLaneHistory({ botId, agentId });
  const info = useCall("system.info", {});
  const profile = useCall("bots.get", { bot_id: botId });
  const methods = info.data?.caps?.panel_methods ?? [];
  const list = useCallback(
    async (path: string) =>
      (await host.call("files.list", { bot_id: botId, path })).entries,
    [host, botId],
  );
  const read = useCallback(
    async (path: string) =>
      (await host.call("files.read", { bot_id: botId, path })).text,
    [host, botId],
  );
  const hasComputer = SCREEN_METHODS.every((name) => methods.includes(name));
  // A paired host from before the Computer panel still shows its bot's browser.
  const hasBrowser =
    !hasComputer &&
    methods.includes("browser.view.open") &&
    profile.data?.browser_enabled !== false;
  const tab = selected === "Computer" && hasBrowser ? "Browser" : selected;
  const tabs = (["Details", "Library", "Computer", "Browser"] as const).filter(
    (name) =>
      (name !== "Library" ||
        (methods.includes("files.list") && methods.includes("files.read"))) &&
      (name !== "Computer" || hasComputer) &&
      (name !== "Browser" || hasBrowser),
  );
  return (
    <div className="space-y-4 text-sm">
      <div
        role="tablist"
        aria-label="Inspector tabs"
        className="flex flex-wrap gap-3"
      >
        {tabs.map((name) => (
          <button
            type="button"
            role="tab"
            className={
              tab === name ? "font-semibold underline" : "text-zinc-400"
            }
            aria-selected={tab === name}
            key={name}
            onClick={() => setTab(name)}
          >
            {name}
          </button>
        ))}
      </div>
      {tab === "Details" ? (
        <div className="space-y-4">
          {profile.data ? (
            <DetailsTab bot={profile.data} available={methods} />
          ) : null}
          {history.isError ? (
            <p role="alert">This host could not load its action history.</p>
          ) : (
            <ActionsTab
              actions={history.data?.actions ?? []}
              botId={botId}
              hostId={hostId}
            />
          )}
        </div>
      ) : null}
      {tab === "Library" && tabs.includes("Library") ? (
        <FilesTab list={list} read={read} />
      ) : null}
      {/* A hidden panel must not keep control of the screen or poll it. */}
      {panelOpen && tab === "Computer" && tabs.includes("Computer") ? (
        <ComputerPanel
          key={`${botId}:${computerRequest}`}
          botId={botId}
          initialSource={computerSource}
        />
      ) : null}
      {panelOpen && tab === "Browser" && hasBrowser ? (
        <BrowserTab botId={botId} />
      ) : null}
    </div>
  );
}
