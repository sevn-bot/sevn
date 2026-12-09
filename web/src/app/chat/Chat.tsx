import { QueryClientProvider } from "@tanstack/react-query";
import {
  type UIEvent,
  useCallback,
  useEffect,
  useId,
  useRef,
  useState,
} from "react";
import type { MethodResult, ProtocolEvent } from "../../client/connection.ts";
import {
  createQueryClient,
  useCall,
  useEvents,
  useHostClient,
  useTicks,
} from "../../client/hooks.ts";
import { ApprovalCard } from "../approvals/ApprovalCard.tsx";
import { MemoriesPanel } from "../bots/MemoriesPanel.tsx";
import { SandboxSettings } from "../bots/SandboxSettings.tsx";
import { ModelPicker } from "../models/ModelPicker.tsx";
import { requestNotificationPermission } from "../notify.ts";
import { botPath, go } from "../routes.ts";
import { RoutinesPanel } from "../routines/RoutinesPanel.tsx";
import { ContextMeter } from "../shell/ContextMeter.tsx";
import { useLaneHistory } from "../shell/RightPanel.tsx";
import { Player } from "../voice/Player.tsx";
import { PushToTalk } from "../voice/PushToTalk.tsx";
import { type LaneAgent, Lanes, toLane } from "./Lanes.tsx";
import { AskChips, RoutingChip } from "./RoutingChip.tsx";

type ListedMessage = MethodResult["messages.list"]["messages"][number];
type LaneRef = { id: string; title: string };

const refreshKinds = new Set([
  "message.created",
  "route.corrected",
  "agent.updated",
  "pending.created",
  "pending.resolved",
  "turn.started",
  "turn.finished",
]);

export function Chat({
  botId,
  agentId = null,
  hostId = null,
}: {
  botId: string;
  agentId?: string | null;
  /** The paired host the chat's client talks to; null for the serving host (routes only). */
  hostId?: string | null;
}) {
  const [client] = useState(() => createQueryClient());
  return (
    <QueryClientProvider client={client}>
      <ChatView botId={botId} agentId={agentId} hostId={hostId} />
    </QueryClientProvider>
  );
}

function ChatView({
  botId,
  agentId,
  hostId,
}: {
  botId: string;
  agentId: string | null;
  hostId: string | null;
}) {
  const host = useHostClient();
  const laneHistory = useLaneHistory({ botId, agentId });
  const messagesQuery = useCall("messages.list", { bot_id: botId });
  const agentsQuery = useCall("agents.list", { bot_id: botId });
  const pendingQuery = useCall("pending.list", {});
  const botQuery = useCall("bots.get", { bot_id: botId });
  const infoQuery = useCall("system.info", {});
  const voice = useCall("voice.status", {});
  const ticks = useTicks("turn.delta");
  const events = useEvents();
  const seenEvents = useRef(0);
  const olderCursor = useRef<string | null | undefined>(undefined);
  const loadingOlder = useRef(false);
  const logRef = useRef<HTMLDivElement>(null);
  const followTail = useRef(true);
  const [older, setOlder] = useState<ListedMessage[]>([]);
  const [draft, setDraft] = useState("");
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [routinesOpen, setRoutinesOpen] = useState(false);
  const routinesPanelId = useId();
  const [settingsError, setSettingsError] = useState("");
  const [pendingOptions, setPendingOptions] = useState<
    Partial<Record<"notifications" | "reply_aloud", boolean>>
  >({});
  const record = useCallback(
    (id: string, audio: Blob) =>
      host.transcribe(id, audio, agentId ?? undefined),
    [host, agentId],
  );
  const speak = useCallback(
    (messageId: string) => host.speak(messageId),
    [host],
  );
  const page = messagesQuery.data?.messages ?? [];
  const messages = [...older, ...chronological(page)];
  const agents = agentsQuery.data?.agents ?? [];
  const laneAgents = lanesFor(agents, aheadByAgent(events));
  const agentIds = new Set(agents.map((agent) => agent.id));
  const pending = (pendingQuery.data?.pending ?? []).filter((item) =>
    agentIds.has(item.agent_id),
  );
  const focused = agents.find((agent) => agent.id === agentId);
  const botName = botQuery.data?.name ?? "";
  const model = botQuery.data?.model ?? "";
  const newest = messages.at(-1);
  const spoken =
    newest?.role === "assistant" &&
    events.some(
      (event) =>
        event.k === "message.created" && event.d.message_id === newest.id,
    )
      ? newest.id
      : null;
  const persisted = new Set(
    messages
      .filter((message) => message.role === "assistant")
      .map((message) => message.turn_id),
  );

  useEffect(() => {
    if (olderCursor.current === undefined && messagesQuery.data !== undefined) {
      olderCursor.current = messagesQuery.data.next_cursor;
    }
  }, [messagesQuery.data]);

  useEffect(() => {
    const node = logRef.current;
    const count = (messagesQuery.data?.messages.length ?? 0) + ticks.length;
    if (
      node === null ||
      !followTail.current ||
      count === 0 ||
      node.scrollHeight <= node.clientHeight
    ) {
      return;
    }
    node.scrollTop = node.scrollHeight;
  }, [messagesQuery.data, ticks]);

  useEffect(() => {
    if (events.length === seenEvents.current) {
      return;
    }
    const fresh = events.slice(seenEvents.current);
    seenEvents.current = events.length;
    if (
      fresh.some(
        (event) => event.k === "audit" && event.d.setting === "sandbox.mode",
      )
    ) {
      void infoQuery.refetch();
    }
    if (!fresh.some((event) => refreshKinds.has(event.k))) {
      return;
    }
    void messagesQuery.refetch();
    void agentsQuery.refetch();
    void pendingQuery.refetch();
  }, [agentsQuery, events, infoQuery, messagesQuery, pendingQuery]);

  const loadOlder = useCallback(async (): Promise<void> => {
    const cursor = olderCursor.current;
    if (cursor == null || loadingOlder.current) {
      return;
    }
    loadingOlder.current = true;
    try {
      const next = await host.call("messages.list", { bot_id: botId, cursor });
      olderCursor.current = next.next_cursor;
      setOlder((current) => [...chronological(next.messages), ...current]);
    } catch {
      // The log stays on the page that loaded. Another scroll can retry.
    } finally {
      loadingOlder.current = false;
    }
  }, [botId, host]);

  const lastAnchor = useRef("");
  const messageCount = messages.length;
  useEffect(() => {
    function reveal() {
      const hash = window.location.hash;
      if (
        !hash.startsWith("#turn-") ||
        lastAnchor.current === hash ||
        messageCount === 0
      )
        return;
      const target = document.getElementById(hash.slice(1));
      followTail.current = false;
      if (target) {
        lastAnchor.current = hash;
        target.scrollIntoView?.({ block: "center" });
      } else if (olderCursor.current) {
        void loadOlder();
      }
    }
    reveal();
    window.addEventListener("hashchange", reveal);
    return () => window.removeEventListener("hashchange", reveal);
  }, [loadOlder, messageCount]);

  function onScroll(event: UIEvent<HTMLDivElement>): void {
    const node = event.currentTarget;
    const fromTail = node.scrollHeight - node.scrollTop - node.clientHeight;
    followTail.current = node.scrollTop !== 0 && fromTail <= 1;
    if (node.scrollTop !== 0) {
      return;
    }
    void loadOlder();
  }

  async function setBotOption(
    option: "notifications" | "reply_aloud",
    value: boolean,
  ): Promise<void> {
    setSettingsError("");
    setPendingOptions((current) => ({ ...current, [option]: value }));
    try {
      if (value && option === "notifications") {
        const permission = await requestNotificationPermission();
        if (permission !== "granted")
          setSettingsError("Browser notifications are unavailable.");
      }
      await host.call("bots.update", { bot_id: botId, [option]: value });
      await botQuery.refetch();
    } catch (caught) {
      setSettingsError(
        caught instanceof Error
          ? caught.message
          : "Could not update bot settings.",
      );
    } finally {
      setPendingOptions((current) => {
        const next = { ...current };
        delete next[option];
        return next;
      });
    }
  }

  async function send(): Promise<void> {
    const text = draft;
    if (text === "") {
      return;
    }
    setDraft("");
    try {
      await host.call(
        "messages.send",
        // The route names the lane. Send to it even before agents.list has
        // loaded; the host refuses an unknown lane instead of rerouting.
        agentId === null
          ? { bot_id: botId, text }
          : { bot_id: botId, text, agent_id: agentId },
      );
    } catch {
      setDraft(text);
    }
  }

  return (
    <section className="space-y-3">
      <div className="flex items-baseline gap-3">
        <button
          type="button"
          className="text-sm text-zinc-400"
          onClick={() => {
            go("/");
          }}
        >
          Bots
        </button>
        {botName !== "" ? (
          <h1 className="text-lg font-medium">{botName}</h1>
        ) : null}
      </div>
      {allowAllOn(infoQuery.data) ? (
        <p className="rounded border border-amber-700 bg-amber-950 px-3 py-2 text-sm">
          Sandbox allow all is on
        </p>
      ) : null}
      <Lanes agents={laneAgents} focusedId={agentId} />
      <div
        ref={logRef}
        role="log"
        className="max-h-80 space-y-2 overflow-y-auto rounded border border-zinc-800 px-3 py-2"
        onScroll={onScroll}
      >
        {messages.map((message) => (
          <div key={message.id}>
            <MessageBody message={message} botId={botId} agents={laneAgents} />
            {voice.data?.can_speak && message.role === "assistant" ? (
              <Player
                messageId={message.id}
                speak={speak}
                playOnArrival={
                  botQuery.data?.reply_aloud === true && spoken === message.id
                }
              />
            ) : null}
          </div>
        ))}
        {groupedTicks(botTicks(ticks, agentIds)).map(([turnId, text]) =>
          persisted.has(turnId) ? null : <p key={turnId}>{text}</p>,
        )}
      </div>
      <div className="space-y-2">
        {pending.map((item) => (
          <ApprovalCard
            key={item.id}
            pendingId={item.id}
            kind={item.kind}
            name={item.name}
            args={item.args}
          />
        ))}
      </div>
      {agentId !== null ? (
        <div className="flex flex-wrap items-baseline gap-2 text-sm text-zinc-400">
          <p>{`Sending to ${focused !== undefined && focused.title !== "" ? focused.title : agentId}`}</p>
          <button
            type="button"
            className="underline"
            onClick={() => {
              go(botPath(hostId, botId));
            }}
          >
            Any lane
          </button>
        </div>
      ) : null}
      <ContextMeter usage={laneHistory.data?.context ?? null} />
      <label className="block text-sm">
        Message
        <input
          className="mt-1 block w-full rounded bg-zinc-900 px-2 py-1"
          value={draft}
          onChange={(event) => {
            setDraft(event.target.value);
          }}
        />
      </label>
      <button
        type="button"
        className="rounded bg-zinc-100 px-3 py-1.5 text-sm font-medium text-zinc-950"
        onClick={() => {
          void send();
        }}
      >
        Send
      </button>
      {voice.data?.can_transcribe ? (
        <PushToTalk enabled botId={botId} transcribe={record} />
      ) : voice.data?.enabled ? (
        <p className="text-sm text-zinc-400">
          Provision Whisper on the host to record a message.
        </p>
      ) : null}
      <div className="rounded border border-zinc-800 px-3 py-2">
        <button
          type="button"
          aria-controls={routinesPanelId}
          aria-expanded={routinesOpen}
          onClick={() => setRoutinesOpen((open) => !open)}
        >
          Routines
        </button>
        <div id={routinesPanelId} className="pt-2" hidden={!routinesOpen}>
          {routinesOpen ? <RoutinesPanel botId={botId} /> : null}
        </div>
      </div>
      <details
        className="rounded border border-zinc-800 px-3 py-2"
        onToggle={(event) => {
          setSettingsOpen(event.currentTarget.open);
        }}
      >
        <summary>Settings</summary>
        {settingsOpen ? (
          <div className="space-y-3 pt-2">
            <ModelPicker botId={botId} model={model} />
            <MemoriesPanel botId={botId} />
            <SandboxSettings botId={botId} />
            <label className="flex items-center gap-2 text-sm">
              <input
                type="checkbox"
                checked={
                  pendingOptions.notifications ??
                  botQuery.data?.notifications ??
                  false
                }
                disabled={pendingOptions.notifications !== undefined}
                onChange={(event) => {
                  void setBotOption("notifications", event.target.checked);
                }}
              />
              Browser notifications
            </label>
            <label className="flex items-center gap-2 text-sm">
              <input
                type="checkbox"
                checked={
                  pendingOptions.reply_aloud ??
                  botQuery.data?.reply_aloud ??
                  false
                }
                disabled={pendingOptions.reply_aloud !== undefined}
                onChange={(event) => {
                  void setBotOption("reply_aloud", event.target.checked);
                }}
              />
              Speak new replies
            </label>
            {settingsError ? (
              <p role="alert" className="text-sm text-red-300">
                {settingsError}
              </p>
            ) : null}
          </div>
        ) : null}
      </details>
    </section>
  );
}

function MessageBody({
  message,
  botId,
  agents,
}: {
  message: ListedMessage;
  botId: string;
  agents: readonly LaneRef[];
}) {
  const text = messageText(message.parts);
  return (
    <div
      id={
        message.turn_id && message.role === "assistant"
          ? `turn-${message.turn_id}`
          : undefined
      }
    >
      {text !== "" ? <p>{text}</p> : null}
      {partViews(message, botId, agents)}
    </div>
  );
}

function partViews(
  message: ListedMessage,
  botId: string,
  agents: readonly LaneRef[],
) {
  const seen = new Map<string, number>();
  return message.parts.map((part) => {
    const base = [
      part.type,
      part.intent,
      part.code,
      part.title,
      part.choices,
      part.text,
    ].join(":");
    const nth = seen.get(base) ?? 0;
    seen.set(base, nth + 1);
    return (
      <PartView
        key={`${message.id}:${base}:${nth}`}
        part={part}
        messageId={message.id}
        botId={botId}
        agents={agents}
      />
    );
  });
}

function PartView({
  part,
  messageId,
  botId,
  agents,
}: {
  part: Record<string, string>;
  messageId: string;
  botId: string;
  agents: readonly LaneRef[];
}) {
  if (part.type === "routing") {
    return (
      <RoutingChip
        messageId={messageId}
        intent={part.intent ?? ""}
        title={part.title ?? ""}
        agents={agents}
      />
    );
  }
  if (part.type === "routing_ask") {
    return (
      <AskChips
        botId={botId}
        messageId={messageId}
        agents={agents}
        choices={part.choices ?? ""}
      />
    );
  }
  if (part.type === "error" && part.code === "path_locked") {
    const holder = part.holder_title ?? "";
    if (holder === "") {
      return null;
    }
    return <p>{`Locked by ${holder}`}</p>;
  }
  if (part.type === "injection") {
    return <span>Possible injection</span>;
  }
  return null;
}

function lanesFor(
  agents: MethodResult["agents.list"]["agents"],
  queued: ReadonlyMap<string, number>,
): LaneAgent[] {
  return agents.map((agent) => {
    const lane = toLane(agent);
    if (typeof lane.ahead === "number") {
      return lane;
    }
    const ahead = queued.get(agent.id);
    if (ahead === undefined) {
      return lane;
    }
    return { ...lane, ahead };
  });
}

function aheadByAgent(events: ProtocolEvent[]): ReadonlyMap<string, number> {
  const jobs = new Map<string, { agentId: string; ahead: number }>();
  for (const event of events) {
    const agentId = event.d.agent_id;
    const jobId = event.d.job_id;
    if (typeof jobId !== "string") continue;
    if (
      event.k === "route.corrected" ||
      event.k === "job.started" ||
      event.k === "job.done"
    ) {
      jobs.delete(jobId);
    }
    if (event.k !== "job.queued") continue;
    const ahead = event.d.ahead;
    if (typeof agentId !== "string" || typeof ahead !== "number") continue;
    jobs.set(jobId, { agentId, ahead });
  }
  return new Map(
    [...jobs.values()].map(({ agentId, ahead }) => [agentId, ahead]),
  );
}

function allowAllOn(
  info: { caps?: { allow_all?: boolean } } | undefined,
): boolean {
  return info?.caps?.allow_all === true;
}

function chronological(rows: ListedMessage[]): ListedMessage[] {
  return [...rows].reverse();
}

function messageText(parts: Record<string, string>[]): string {
  return parts
    .filter((part) => part.type !== "question")
    .map((part) => part.text ?? "")
    .join("");
}

function botTicks(
  ticks: Record<string, unknown>[],
  agentIds: ReadonlySet<string>,
): Record<string, unknown>[] {
  return ticks.filter((tick) => {
    const agentId = tick.agent_id;
    return typeof agentId === "string" && agentIds.has(agentId);
  });
}

function groupedTicks(
  ticks: Record<string, unknown>[],
): Array<[string, string]> {
  const order: string[] = [];
  const text = new Map<string, string>();
  for (const tick of ticks) {
    const turnId = typeof tick.turn_id === "string" ? tick.turn_id : "";
    const delta = typeof tick.text === "string" ? tick.text : "";
    if (!text.has(turnId)) {
      order.push(turnId);
    }
    text.set(turnId, (text.get(turnId) ?? "") + delta);
  }
  return order.map((turnId) => [turnId, text.get(turnId) ?? ""]);
}
