import { methods } from "../contracts/methods.ts";
import type { PanelMethods, PanelParams } from "./activity.ts";
import { advertisedCaps, onCapsChange } from "./device/index.ts";
import { deviceLink } from "./device/link.ts";
import {
  CspBlocked,
  HostIdentityChanged,
  IncompatibleHost,
  KeyringLocked,
  KeyringUnavailable,
  ProtocolError,
  Unauthorized,
} from "./errors.ts";
import {
  type DeviceKey,
  fingerprint,
  signAuth,
  verifyChallenge,
} from "./keys.ts";
import { isLoopbackHost } from "./profiles.ts";
import { ScreencastFrames, type ScreencastHandler } from "./screencast.ts";
import { EdgeWebRtcTransport, WebRtcTransport } from "./transports/webrtc.ts";
import { closeCode, messageText } from "./transports/ws.ts";
import { uploadVoice, VoiceFrames } from "./voice.ts";

export type { ScreencastFrame, ScreencastHandler } from "./screencast.ts";

const INITIAL_BACKOFF_MS = 500;
const MAX_BACKOFF_MS = 10_000;
const CONNECT_TIMEOUT_MS = 15_000;
const DIRECT_FALLBACK_TIMEOUT_MS = 3_000;
const EDGE_UNREACHABLE_REASONS = new Set([
  "ice_failed",
  "ice_timeout",
  "turn_failed",
]);
const SYNC_LIMIT = 200;
const EVENT_BUFFER_CAP = 500;
const SCREEN_VIDEO_DRAIN_MS = 10_000;
export type MethodName = keyof typeof methods;

type RuntimeName =
  | "pydantic_ai"
  | "claude"
  | "codex"
  | "opencode"
  | `acp:${string}`;
type AccessName = "workspace" | "full" | "isolated";
type ApprovalPolicy = "ask" | "auto" | "allow_all";
type NetworkFlag = "on" | "off";
type AgentStatus = "running" | "waiting" | "idle" | "done" | "archived";

type Bot = {
  id: string;
  name: string;
  title: string;
  scope: string;
  instructions: string;
  avatar: string;
  runtime: RuntimeName;
  backup_runtime?: RuntimeName | null;
  backup_model?: string | null;
  model: string;
  effort: string | null;
  access: AccessName;
  approval_policy: ApprovalPolicy;
  network: NetworkFlag;
  workspace_path: string;
  folder_id: string | null;
  paused: boolean;
  can_create_bots: boolean;
  notifications?: boolean;
  reply_aloud?: boolean;
  browser_enabled?: boolean;
  computer_use?: boolean;
  created_by: string;
  created_by_agent_id?: string | null;
  created_from_message_id?: string | null;
  creation_depth?: number;
  created_at: string;
  updated_at: string;
};

type ModelInfo = {
  runtime?: RuntimeName;
  id: string;
  provider: string;
  name: string;
};

type Agent = {
  id: string;
  bot_id: string;
  thread_id: string;
  title: string;
  summary: string;
  status: AgentStatus;
  runtime: RuntimeName;
  runtime_session_ref: string | null;
  origin_job_id: string | null;
  isolation: string;
  created_at: string;
  last_activity_at: string;
};

type ChatMessage = {
  id: string;
  thread_id: string;
  turn_id: string;
  agent_id: string;
  role: string;
  author: string;
  parts: Record<string, string>[];
  created_at: string;
};

type Memory = {
  id: string;
  bot_id: string;
  text: string;
  tier: "pinned" | "recall";
  origin: "user" | "bot";
  revision: number;
};

/** The owner card of a device-grant approval (plan 0085 D3). */
export type DeviceGrantCard = {
  text: string;
  options: Array<{ id: string; label: string }>;
  device_id: string;
  cap: string;
  risk: string;
};

type PendingItem = {
  id: string;
  turn_id: string;
  agent_id: string;
  kind: string;
  tool_call_id: string | null;
  name: string;
  args: Record<string, unknown>;
  status: string;
  card?: DeviceGrantCard | null;
};

export type FleetBotStatus = "running" | "waiting" | "idle" | "quiet";

export type FleetBot = {
  id: string;
  name: string;
  title: string;
  avatar: string;
  paused: boolean;
  status: FleetBotStatus;
  open_agents: number;
  waiting: number;
};

export type FleetOption = { id: string; label: string };

export type FleetWaiting = {
  id: string;
  kind: string;
  text: string;
  name: string;
  args: Record<string, unknown>;
  options: FleetOption[];
  priority: "low" | "normal" | "high";
  due_by: string | null;
  blocking: boolean;
  bot_id: string;
  bot_name: string;
  agent_id: string;
  agent_title: string;
  turn_id: string;
  created_at: string;
};

export type FleetFinished = {
  turn_id: string;
  status: string;
  preview: string;
  bot_id: string;
  bot_name: string;
  agent_id: string;
  agent_title: string;
  finished_at: string;
};

export type FleetDay = {
  bot_id: string;
  day: string;
  turns: number;
  cost_usd: number;
  unpriced: number;
};

export type FleetKpi = {
  key: string;
  label: string;
  value: number | null;
  unit: string;
  source: string;
  note: string;
  limit?: number | null;
  unpriced?: number | null;
  subscription?: number | null;
  budget_usd?: number | null;
  level?: "ok" | "warn" | "over" | null;
};

export type RoutineStatus = "active" | "paused" | "cancelled";

export type RoutineTrigger = "cron" | "interval" | "once" | "webhook";

export type RoutineSchedule = {
  trigger_kind?: RoutineTrigger;
  interval_s?: number | null;
  once_at?: string | null;
  missed_policy?: "run_once" | "skip";
  continue_agent_id?: string | null;
  silent_allowed?: boolean;
};

export type EvalKind = "offline" | "online" | "decisions";

export type EvalRun = {
  id: string;
  kind: EvalKind;
  suite: string;
  bot_id: string | null;
  runtime: string;
  model: string;
  started_at: string;
  finished_at: string | null;
  status: string;
  summary: Record<string, unknown>;
};

export type EvalScore = {
  id: string;
  run_id: string;
  case: string;
  turn_id: string | null;
  evaluator: string;
  score: number | null;
  passed: boolean | null;
  reason: string;
  cost_usd: number | null;
  trace_id: string | null;
};

export type RoutineRun = {
  id: string;
  routine_id: string;
  job_id: string;
  agent_id: string;
  scheduled_for: string;
  started_at: string | null;
  status: string;
  silent: boolean;
  useful: boolean;
  cost_usd: number | null;
  error: Record<string, unknown> | null;
};

export type Routine = {
  id: string;
  bot_id: string;
  name: string;
  schedule: string;
  timezone: string;
  text: string;
  status: RoutineStatus;
  paused_reason: string | null;
  next_run: string | null;
  last_run: string | null;
  created_at: string;
  updated_at: string;
  enabled?: boolean;
  last_run_at?: string | null;
  last_useful_at?: string | null;
  route_id?: string | null;
} & RoutineSchedule;

export type FleetRoutine = {
  id: string;
  bot_id: string;
  bot_name: string;
  name: string;
  schedule: string;
  timezone: string;
  status: RoutineStatus;
  paused_reason: string | null;
  next_run: string | null;
  last_run: string | null;
  last_outcome: "ok" | "noop" | "failed" | "cancelled" | "running" | null;
  last_useful_at: string | null;
  runs_30d: number;
  cost_30d_usd: number;
  cost_per_run_usd: number | null;
  unpriced_runs_30d: number;
  runs_next_7d: number;
  candidate_to_cancel: boolean;
};

export type MetricStatus = "ok" | "stale" | "error" | "conflict";

export type FleetMetric = {
  key: string;
  label: string;
  value: number | null;
  unit: string;
  source: string;
  as_of: string;
  bot_id: string;
  bot_name: string;
  status: MetricStatus;
  delta_24h: number | null;
  freshness_minutes: number;
  shareable: boolean;
  reports: {
    bot_id: string;
    bot_name: string;
    value: number | null;
    as_of: string;
    source: string;
  }[];
};

export type OllamaStatus = {
  configured: boolean;
  reachable: boolean | null;
  models: string[];
  loaded: { name: string; vram_bytes: number | null }[];
  error: string | null;
  checked_at: string | null;
};

export type FleetHost = {
  as_of: string;
  version: string;
  queued_jobs: number;
  running_turns: number;
  max_running_turns: number;
  ollama: OllamaStatus;
};

export type BriefIssue = { kind: string; text: string };

export type FleetBrief = {
  built_at: string;
  since: string;
  kpis: FleetKpi[];
  metric_changes: FleetMetric[];
  decisions: FleetWaiting[];
  decisions_total: number;
  finished_done: number;
  finished_failed: number;
  finished_top: FleetFinished[];
  routines_today: {
    id: string;
    name: string;
    bot_name: string;
    next_run: string | null;
    runs: number;
    cost_per_run_usd: number | null;
  }[];
  routines_today_usd: number;
  routines_today_unpriced: number;
  broken: BriefIssue[];
};

export type ShareRecord = {
  id: string;
  label: string;
  bot_id: string | null;
  status: "active" | "expired" | "revoked";
  created_at: string;
  expires_at: string;
  revoked_at: string | null;
  last_opened_at: string | null;
  opens: number;
};

export type DeviceScope = "owner" | "member" | "read_only";

export type DeviceRecord = {
  id: string;
  name: string;
  platform: string;
  scope: DeviceScope;
  created_at: string;
  last_seen: string | null;
  revoked_at: string | null;
  // Plan 0085 D2: the device capabilities it last advertised (`device.camera`, …).
  caps: string[];
};

export type DeviceGrantRecord = {
  id: string;
  device_id: string;
  bot_id: string;
  cap: string;
  options: Record<string, unknown>;
  granted_at: string;
  revoked_at: string | null;
};

export type SharedFleet = {
  as_of: string;
  label: string;
  scope_bot_name: string | null;
  expires_at: string;
  kpis: FleetKpi[];
  bots: { id: string; name: string; status: string }[];
  metrics: {
    key: string;
    label: string;
    value: number | null;
    unit: string;
    source: string;
    as_of: string;
    status: MetricStatus;
    delta_24h: number | null;
    reports: {
      bot_name: string;
      value: number | null;
      as_of: string;
      source: string;
    }[];
  }[];
  days: string[];
  activity: FleetDay[];
  upcoming: {
    name: string;
    bot_name: string;
    schedule: string;
    timezone: string;
    status: RoutineStatus;
    paused_reason: string | null;
    next_run: string | null;
    cost_per_run_usd: number | null;
    runs_next_7d: number;
  }[];
  projection_7d_usd: number | null;
  waiting: number;
  finished_24h: { done: number; failed: number };
};

export type FleetOverview = {
  as_of: string;
  days: string[];
  kpis: FleetKpi[];
  bots: FleetBot[];
  metrics: FleetMetric[];
  host: FleetHost;
  upcoming: FleetRoutine[];
  projection_7d_usd: number;
  projection_unpriced: number;
  waiting: FleetWaiting[];
  finished: FleetFinished[];
  activity: FleetDay[];
};

export type SecretScope = "host" | "bot" | "agent";
export type SecretKind = "api_key" | "token" | "password" | "otp" | "oauth";
export type SecretMetadata = {
  name: string;
  scope: SecretScope;
  owner_id: string;
  kind: SecretKind;
  used_by: string[];
  last_used_at: string | null;
};
type SecretNameParams = {
  name: string;
  scope?: SecretScope;
  owner_id?: string;
  op_id?: string;
};
type SecretReceipt = { request_id: string; name: string; status: string };

export type SigninAttempt = {
  request_id: string;
  runtime: string;
  status: "pending" | "complete" | "failed";
  url?: string | null;
  code?: string | null;
};

export type HostProfile = {
  level: "restricted" | "standard" | "full";
  packages: "never" | "ask" | "allow";
  services: "never" | "ask" | "allow";
  sudo: "never" | "ask" | "allow";
  docker_socket: boolean;
  fs_extra_roots: string[];
};
export type HostProfileResult = {
  profile: HostProfile;
  sources: Record<keyof HostProfile, "default" | "config" | "control.toml">;
};
export type AuditEntry = {
  id: number;
  at: string;
  actor: "owner" | "bot" | "host";
  action: string;
  outcome: string;
  device_id: string | null;
  session_id: string | null;
  bot_id: string | null;
  detail: Record<string, unknown>;
};
type FsGrant = { path: string; mode: "ro" | "rw" };

export type McpConfig = {
  name: string;
  transport: "stdio" | "http";
  command?: string | null;
  args?: string[];
  url?: string | null;
  env_refs?: Record<string, string>;
  header_refs?: Record<string, string>;
  auth?: "none" | "secret_refs" | "oauth";
  enabled?: boolean;
};

export type McpServer = McpConfig & {
  id: string;
  created_at: string;
  allowed: boolean;
  signed_in: boolean;
};

type McpServerOperation = { server_id: string; op_id?: string };

/** One user input event for a bot's browser (plan 0060 D6), in page CSS pixels. */
export type BrowserInputEvent =
  | { type: "move"; x: number; y: number }
  | { type: "click"; x: number; y: number }
  | { type: "scroll"; x: number; y: number; dx: number; dy: number }
  | { type: "key"; key: string }
  | { type: "text"; text: string };

export type BrowserAssistInfo = { assist_id: string; reason: string };

export type MethodParams = PanelParams & {
  "bots.fs_list": { bot_id: string };
  "bots.fs_grant": {
    bot_id: string;
    path: string;
    mode: FsGrant["mode"];
    op_id?: string;
  };
  "bots.fs_revoke": { bot_id: string; path: string; op_id?: string };
  "control.get": Record<string, never>;
  "control.set": {
    patch: Partial<HostProfile>;
    confirmation?: string;
    op_id?: string;
  };
  "control.confirm": { code: string; op_id?: string };
  "audit.list": { after?: number; limit?: number };
  "system.info": Record<string, never>;
  "secret.submit": { request_id: string; value: string; op_id?: string };
  "secrets.list": Record<string, never>;
  "secrets.rotate": SecretNameParams;
  "secrets.remove": SecretNameParams;
  "runtime.signin": { runtime: string; op_id?: string };
  "runtime.signin.status": { request_id: string };
  "system.ping": { note: string; op_id?: string };
  "link.offer": { sdp: string };
  "link.candidate": {
    candidate: string;
    sdp_mid?: string | null;
    sdp_mline_index?: number | null;
  };
  "link.close": Record<string, never>;
  "sync.since": { seq: number; limit?: number };
  "apps.read": { bot_id: string; message_id: string; attachment_id: string };
  "ui.action": {
    surface_id: string;
    action: string;
    data: Record<string, unknown>;
    op_id?: string;
  };
  "host.set_sandbox_mode": {
    mode: "allow_all" | "enforced";
    confirm: string;
    op_id?: string;
  };
  "bots.create": {
    name: string;
    title?: string;
    scope?: string;
    instructions?: string;
    avatar?: string;
    runtime?: RuntimeName;
    model?: string;
    effort?: string;
    access?: AccessName;
    approval_policy?: ApprovalPolicy;
    folder_id?: string;
    notifications?: boolean;
    reply_aloud?: boolean;
    op_id?: string;
  };
  "bots.list": Record<string, never>;
  "bots.get": { bot_id: string };
  "bots.update": {
    bot_id: string;
    name?: string;
    title?: string;
    scope?: string;
    instructions?: string;
    avatar?: string;
    runtime?: RuntimeName;
    model?: string;
    backup_runtime?: RuntimeName | null;
    backup_model?: string | null;
    effort?: string;
    access?: AccessName;
    approval_policy?: ApprovalPolicy;
    network?: NetworkFlag;
    computer_use?: boolean;
    browser_enabled?: boolean;
    folder_id?: string;
    paused?: boolean;
    can_create_bots?: boolean;
    notifications?: boolean;
    reply_aloud?: boolean;
    op_id?: string;
  };
  "bots.delete": { bot_id: string; purge?: boolean; op_id?: string };
  "agents.list": { bot_id: string };
  "agents.get": { agent_id: string };
  "agents.switch_runtime": {
    agent_id: string;
    runtime: RuntimeName;
    op_id?: string;
  };
  "models.list": { include_cli?: boolean };
  "skills.list": { bot_id: string };
  "skills.enable": {
    bot_id: string;
    name: string;
    on: boolean;
    op_id?: string;
  };
  "mcp.secret_refs": Record<string, never>;
  "mcp.list": { bot_id?: string };
  "mcp.add": McpConfig & { op_id?: string };
  "mcp.update": Partial<McpConfig> & McpServerOperation;
  "mcp.remove": McpServerOperation;
  "mcp.allow": McpServerOperation & { bot_id: string };
  "mcp.deny": McpServerOperation & { bot_id: string };
  "mcp.test": { server_id: string };
  "mcp.oauth_start": McpServerOperation & {
    redirect_uri?: string;
    grant?: "authorization_code" | "device_code";
  };
  "mcp.oauth_complete": { state: string; code: string; op_id?: string };
  "messages.send": {
    bot_id: string;
    text: string;
    agent_id?: string;
    new_agent?: boolean;
    op_id?: string;
  };
  "messages.reroute": {
    message_id: string;
    agent_id?: string;
    new?: boolean;
    op_id?: string;
  };
  "messages.list": { bot_id: string; cursor?: string };
  "memories.list": { bot_id: string };
  "memories.update": {
    id: string;
    text: string;
    revision?: number;
    op_id?: string;
  };
  "memories.delete": { id: string; op_id?: string };
  "memories.pin": {
    id: string;
    tier?: "pinned" | "recall";
    revision?: number;
    op_id?: string;
  };
  "pending.list": Record<string, never>;
  "pending.answer": {
    pending_id: string;
    answer?: "approve" | "deny";
    option_id?: string;
    text?: string;
    op_id?: string;
  };
  "turns.snapshot": { turn_id: string };
  "turns.cancel": { turn_id: string; op_id?: string };
  "fleet.overview": { bot_id?: string };
  "fleet.brief": Record<string, never>;
  "shares.create": {
    label: string;
    bot_id?: string | null;
    expires_in_hours?: number;
    op_id?: string;
  };
  "shares.list": Record<string, never>;
  "shares.revoke": { share_id: string; op_id?: string };
  "voice.status": Record<string, never>;
  "voice.transcribe": {
    bot_id: string;
    stream_id: string;
    agent_id?: string;
    op_id?: string;
  };
  "voice.speak": { message_id: string };
  "browser.view.open": { bot_id: string };
  "browser.view.close": { view_id: string };
  "browser.input": { bot_id: string } & BrowserInputEvent;
  "browser.assist.done": { assist_id: string; op_id?: string };
  "screen.sources": { bot_id: string };
  "screen.open": {
    bot_id: string;
    source: ScreenSourceName;
    mode?: "view" | "control";
  };
  "screen.control": { session_id: string; on: boolean };
  "screen.close": { session_id: string };
  "screen.snapshot": { bot_id: string; source?: ScreenSourceName };
  "screen.input": { session_id: string; event: Record<string, unknown> };
  "screen.stop_bot": { bot_id: string; session_id?: string };
  "routines.list": { bot_id?: string; include_cancelled?: boolean };
  "routines.create": {
    bot_id: string;
    name: string;
    schedule?: string;
    timezone?: string;
    text: string;
    op_id?: string;
  } & RoutineSchedule;
  "routines.update": {
    routine_id: string;
    name?: string;
    schedule?: string;
    timezone?: string;
    text?: string;
    op_id?: string;
  } & RoutineSchedule;
  "routines.pause": { routine_id: string; op_id?: string };
  "routines.resume": { routine_id: string; op_id?: string };
  "routines.cancel": { routine_id: string; op_id?: string };
  "routines.test": { routine_id: string; op_id?: string };
  "routines.runs": { routine_id: string; limit?: number };
  "evals.runs": {
    bot_id?: string;
    kind?: EvalKind;
    limit?: number;
    before?: string;
  };
  "evals.scores": { run_id: string };
  "pairing.start": {
    name?: string | null;
    scope?: DeviceScope;
    direct_url?: string | null;
    op_id?: string;
  };
  "devices.list": Record<string, never>;
  "devices.rename": { id: string; name: string; op_id?: string };
  "devices.revoke": { id: string; op_id?: string };
  "push.register": {
    pubkey_x25519?: string | null;
    token?: string | null;
    platform?: string;
    op_id?: string;
  };
  "push.register_activity": {
    device_id: string;
    activity_token: string;
    op_id?: string;
  };
  "files.upload": {
    bot_id: string;
    name: string;
    mime: string;
    data: string;
    op_id?: string;
  };
  "files.upload_begin": {
    bot_id: string;
    name: string;
    mime: string;
    size?: number;
    op_id?: string;
  };
  "files.upload_append": { upload_id: string; data: string; op_id?: string };
  "files.upload_finish": { upload_id: string; op_id?: string };
  "devices.self": Record<string, never>;
  "device_grants.list": { device_id?: string; bot_id?: string };
  "device_grants.grant": {
    device_id: string;
    bot_id: string;
    cap: string;
    options?: Record<string, unknown>;
    op_id?: string;
  };
  "device_grants.revoke": { id: string; op_id?: string };
  "device.upload": {
    call_id: string;
    data: string;
    name?: string;
    mime?: string;
    more?: boolean;
    upload_id?: string;
    op_id?: string;
  };
};

export type MethodResult = PanelMethods & {
  "secret.submit": SecretReceipt;
  "secrets.list": { secrets: SecretMetadata[] };
  "secrets.rotate": SecretReceipt;
  "secrets.remove": { name: string; status: "removed" };
  "runtime.signin": SigninAttempt;
  "runtime.signin.status": SigninAttempt;
  "bots.fs_list": { grants: FsGrant[] };
  "bots.fs_grant": FsGrant;
  "bots.fs_revoke": { path: string };
  "control.get": HostProfileResult;
  "control.set": HostProfileResult;
  "control.confirm": { confirmed: boolean };
  "audit.list": { rows: AuditEntry[] };
  "system.info": {
    host_id: string;
    version: string;
    proto: number;
    caps: {
      allow_all: boolean;
      panel_methods?: string[];
      computer_use?: boolean;
      computer_use_wayland?: boolean;
      link?: boolean;
      link_stats?:
        | {
            conn_id: string;
            rtt_ms: number | null;
            bytes_sent: number;
            bytes_received: number;
            candidate_type: string;
          }[]
        | null;
    };
    session_scope?: DeviceScope;
    host_pubkey_fp: string;
  };
  "system.ping": { seq: number };
  "link.offer": { answer_sdp: string; candidates: string[] };
  "link.candidate": { ok: boolean };
  "link.close": { ok: boolean };
  "sync.since": { host_seq: number; next_seq: number; more: boolean };
  "apps.read": { html: string };
  "ui.action": { surface_id: string; job_id: string | null; seq: number };
  "host.set_sandbox_mode": { mode: "allow_all" | "enforced" };
  "bots.create": Bot;
  "bots.list": { bots: Bot[] };
  "bots.get": Bot;
  "bots.update": Bot;
  "bots.delete": { id: string };
  "agents.list": { agents: Agent[] };
  "agents.get": Agent;
  "agents.switch_runtime": Agent;
  "models.list": { models: ModelInfo[] };
  "skills.list": {
    skills: {
      name: string;
      enabled: boolean;
      problem?: string | null;
      description?: string;
    }[];
  };
  "skills.enable": { ok: boolean };
  "mcp.secret_refs": { secrets: { name: string; exists: boolean }[] };
  "mcp.list": { servers: McpServer[] };
  "mcp.add": McpServer;
  "mcp.update": McpServer;
  "mcp.remove": { ok: boolean };
  "mcp.allow": { ok: boolean };
  "mcp.deny": { ok: boolean };
  "mcp.test": { tools: { name: string; description: string | null }[] };
  "mcp.oauth_start": {
    state?: string | null;
    authorization_url?: string | null;
    user_code?: string | null;
    verification_uri?: string | null;
  };
  "mcp.oauth_complete": { ok: boolean };
  "messages.send": { job_id: string; agent_id: string };
  "messages.reroute": { job_id: string; agent_id: string };
  "messages.list": { messages: ChatMessage[]; next_cursor: string | null };
  "memories.list": { memories: Memory[] };
  "memories.update": Memory;
  "memories.delete": { id: string };
  "memories.pin": Memory;
  "pending.list": { pending: PendingItem[] };
  "pending.answer": { id: string; status: string; job_id?: string | null };
  "turns.snapshot": { text: string; status: string };
  "turns.cancel": { turn_id: string; status: string };
  "fleet.overview": FleetOverview;
  "fleet.brief": FleetBrief;
  "shares.create": { share: ShareRecord; path: string };
  "shares.list": { shares: ShareRecord[] };
  "shares.revoke": ShareRecord;
  "voice.status": {
    enabled: boolean;
    can_transcribe: boolean;
    can_speak: boolean;
  };
  "voice.transcribe": { job_id: string; agent_id: string; text: string };
  "voice.speak": { stream_id: string };
  "browser.view.open": {
    view_id: string | null;
    assist?: BrowserAssistInfo | null;
  };
  "browser.view.close": { closed: boolean };
  "browser.input": { ok: boolean };
  "browser.assist.done": { done: boolean };
  "screen.sources": { sources: ScreenSourceInfo[] };
  "screen.open": {
    session_id: string;
    signal: {
      kind: "screen";
      session_id: string;
      source: ScreenSourceName;
      mode: "view" | "control";
    };
  };
  "screen.control": { ok: boolean; control: boolean; paused: boolean };
  "screen.close": { closed: boolean };
  "screen.snapshot": {
    mime: string;
    data: string;
    width: number;
    height: number;
  };
  "screen.input": { ok: boolean };
  "screen.stop_bot": {
    turn_id?: string | null;
    status: string;
    cancelled: boolean;
  };
  "routines.list": { routines: Routine[] };
  "routines.create": Routine & { secret?: string | null };
  "routines.update": Routine;
  "routines.pause": Routine;
  "routines.resume": Routine;
  "routines.cancel": Routine;
  "routines.test": { job_id: string };
  "routines.runs": { runs: RoutineRun[] };
  "evals.runs": { runs: EvalRun[] };
  "evals.scores": { scores: EvalScore[] };
  "pairing.start": {
    ticket: string;
    qr_uri: string;
    short_code: string;
    expires_at: string;
  };
  "devices.list": { devices: DeviceRecord[] };
  "devices.rename": DeviceRecord;
  "devices.revoke": DeviceRecord;
  "push.register": { device_id: string; registered: boolean };
  "push.register_activity": { device_id: string; registered: boolean };
  "files.upload": { attachment_id: string; path: string; size: number };
  "files.upload_begin": {
    upload_id: string;
    received: number;
    chunk_size: number;
  };
  "files.upload_append": { upload_id: string; received: number };
  "files.upload_finish": { attachment_id: string; path: string; size: number };
  "devices.self": DeviceRecord;
  "device_grants.list": { grants: DeviceGrantRecord[] };
  "device_grants.grant": DeviceGrantRecord;
  "device_grants.revoke": DeviceGrantRecord;
  "device.upload": {
    attachment_id?: string | null;
    size: number;
    upload_id?: string | null;
  };
};

export type Status =
  | "connecting"
  | "connected"
  | "reconnecting"
  /** WebRTC/TURN could not connect; retried in the background with the normal backoff. */
  | "edge_unreachable"
  | "unauthorized"
  | "incompatible"
  | "identity_changed"
  | "blocked"
  /** The Linux app's keyring is locked: the device key cannot sign yet; it keeps redialling. */
  | "keyring_locked"
  /** The Secret Service is unreachable right now; retry like a locked keyring. */
  | "keyring_unavailable";

export type ProtocolEvent = {
  s: number;
  k: string;
  d: Record<string, unknown>;
};

export type ScreenVideoHandler = (stream: MediaStream | null) => void;
export type ScreenSourceName = "host" | "browser" | "desktop";
export type ScreenSourceInfo = {
  source: ScreenSourceName;
  available: boolean;
  status: "available" | "needs_permission" | "unavailable";
  control: boolean;
  reason?: string | null;
};

type VoiceMethods = {
  transcribe: (
    botId: string,
    audio: Blob,
    agentId?: string,
  ) => Promise<MethodResult["voice.transcribe"]>;
  speak: (messageId: string) => Promise<Blob>;
};

export type ClientStatus = Status | "idle" | "refused";

export type Connection = VoiceMethods & {
  /** Screencast frames of a bot's browser view (plan 0060 D5). Returns an unsubscribe. */
  onScreencast: (handler: ScreencastHandler) => () => void;
  /** WebRTC screen video tracks (plan 0075 D7). Returns an unsubscribe. */
  onScreenVideo: (handler: ScreenVideoHandler) => () => void;
  /** Negotiate the screen video track on the WebRTC link before `screen.open`. */
  enableScreenVideo?: () => Promise<void>;
  call: <M extends MethodName>(
    method: M,
    params: MethodParams[M],
  ) => Promise<MethodResult[M]>;
  onEvent: (handler: (event: ProtocolEvent) => void) => void;
  offEvent: (handler: (event: ProtocolEvent) => void) => void;
  onTick: (
    kind: string,
    handler: (data: Record<string, unknown>) => void,
  ) => void;
  offTick: (
    kind: string,
    handler: (data: Record<string, unknown>) => void,
  ) => void;
  onStatus: (handler: (status: Status) => void) => void;
  close: () => void;
};

/**
 * One host's protocol surface as the app uses it (plan 0055 W6 follow-up): the serving
 * host's module-level connection, or one paired host's direct connection.
 */
export type HostClient = VoiceMethods & {
  /** Screencast frames of a bot's browser view (plan 0060 D5). Returns an unsubscribe. */
  onScreencast?: (handler: ScreencastHandler) => () => void;
  /** Screen video track updates from sevn-link (plan 0075 D7). */
  onScreenVideo?: (handler: ScreenVideoHandler) => () => void;
  /** Negotiate the screen video track on this host's WebRTC link (plan 0075 D7). */
  enableScreenVideo?: () => Promise<void>;
  /** Connection status changes for this host; called once with the current status. */
  onStatus?: (handler: (status: ClientStatus) => void) => () => void;
  call: <M extends MethodName>(
    method: M,
    params: MethodParams[M],
  ) => Promise<MethodResult[M]>;
  onEvent: (handler: (event: ProtocolEvent) => void) => () => void;
  onTick: (
    kind: string,
    handler: (data: Record<string, unknown>) => void,
  ) => () => void;
};

/**
 * A paired device's credentials for one host (plan 0055 D3, D6). With these, the client
 * answers the host's `challenge` instead of sending a token.
 */
export type DeviceAuth = {
  id: string;
  /**
   * The device key: a non-extractable WebCrypto key (web) or a handle to the Linux app's
   * Secret Service key. It signs through `platform().keys`, never leaving its store.
   */
  key: DeviceKey;
  /** The pinned host public key (base64url) and its fingerprint (`host_pubkey_fp`). */
  hostPubkey: string;
  hostFp: string;
};

export type EdgeConnectOptions = {
  /** The edge base URL (`http(s)://` or `ws(s)://`) for a remote host profile (0080 D4). */
  edgeUrl: string;
  hostId: string;
};

export type ConnectOptions = {
  url: string;
  token?: string;
  lastSeq?: number;
  device?: DeviceAuth;
  /** Plan 0080 D4/D6: connect through the edge WebRTC transport instead of a direct socket. */
  edge?: EdgeConnectOptions;
  /** An edge profile that also has a usable direct URL tries that direct path first. */
  preferDirect?: boolean;
  /** `auto` upgrades to local WebRTC when the host advertises `link` (0065 D7). */
  transport?: "auto" | "ws";
  /** Test override for the 5 s ICE fallback (0065 D7). */
  iceTimeoutMs?: number;
  /** Test override for how long a screen-video switch waits for old-link work to drain. */
  screenVideoDrainMs?: number;
  /** Called from the first status on, so a refusal before `welcome` is seen too. */
  onStatus?: (status: Status) => void;
};

type Pending = {
  resolve: (value: unknown) => void;
  reject: (error: unknown) => void;
  transport: "ws" | "link";
};

type TickHandler = (data: Record<string, unknown>) => void;
type EventHandler = (event: ProtocolEvent) => void;

const tickListeners: Array<{ kind: string; handler: TickHandler }> = [];
const eventListeners: EventHandler[] = [];
const screencastListeners: ScreencastHandler[] = [];
const screenVideoListeners: ScreenVideoHandler[] = [];
let replayedScreenVideo: MediaStream | null = null;
const statusListeners: Array<(status: Status | "idle") => void> = [];

let active: Connection | null = null;
let activeStatus: Status | "idle" = "idle";
let stopInflight: (() => void) | null = null;

function setActiveStatus(next: Status | "idle"): void {
  if (activeStatus === next) {
    return;
  }
  activeStatus = next;
  for (const handler of [...statusListeners]) {
    handler(next);
  }
}

/** Connection status from the serving host's module-level connection. */
export function onStatus(
  handler: (status: Status | "idle") => void,
): () => void {
  statusListeners.push(handler);
  handler(activeStatus);
  return () => {
    const index = statusListeners.indexOf(handler);
    if (index >= 0) {
      statusListeners.splice(index, 1);
    }
  };
}

export function cancelConnect(): void {
  stopInflight?.();
}

export function onTick(kind: string, handler: TickHandler): () => void {
  const entry = { kind, handler };
  tickListeners.push(entry);
  active?.onTick(kind, handler);
  return () => {
    const index = tickListeners.indexOf(entry);
    if (index >= 0) {
      tickListeners.splice(index, 1);
    }
    active?.offTick(kind, handler);
  };
}

/** Screencast frames from the serving host's connection, across reconnects. */
export function onScreencast(handler: ScreencastHandler): () => void {
  screencastListeners.push(handler);
  return () => {
    const index = screencastListeners.indexOf(handler);
    if (index >= 0) {
      screencastListeners.splice(index, 1);
    }
  };
}

/** Screen video tracks from the serving host's WebRTC link, across reconnects. */
export function onScreenVideo(handler: ScreenVideoHandler): () => void {
  screenVideoListeners.push(handler);
  if (replayedScreenVideo !== null) {
    handler(replayedScreenVideo);
  }
  return () => {
    const index = screenVideoListeners.indexOf(handler);
    if (index >= 0) {
      screenVideoListeners.splice(index, 1);
    }
  };
}

/** Negotiate screen video on the serving host's WebRTC link before opening a screen. */
export function enableScreenVideo(): Promise<void> {
  return active?.enableScreenVideo?.() ?? Promise.resolve();
}

export function onEvent(handler: EventHandler): () => void {
  eventListeners.push(handler);
  active?.onEvent(handler);
  return () => {
    const index = eventListeners.indexOf(handler);
    if (index >= 0) {
      eventListeners.splice(index, 1);
    }
    active?.offEvent(handler);
  };
}

function attachListeners(connection: Connection): void {
  connection.onScreencast((frame) => {
    for (const handler of [...screencastListeners]) handler(frame);
  });
  connection.onScreenVideo((stream) => {
    replayedScreenVideo = stream;
    for (const handler of [...screenVideoListeners]) handler(stream);
  });
  for (const entry of tickListeners) {
    connection.onTick(entry.kind, entry.handler);
  }
  for (const handler of eventListeners) {
    connection.onEvent(handler);
  }
}

export function call<M extends MethodName>(
  method: M,
  params: MethodParams[M],
): Promise<MethodResult[M]> {
  if (active === null) {
    return Promise.reject(new Error("not connected"));
  }
  return active.call(method, params);
}

export function transcribe(botId: string, audio: Blob, agentId?: string) {
  return (
    active?.transcribe(botId, audio, agentId) ??
    Promise.reject(new Error("not connected"))
  );
}

export function speak(messageId: string) {
  return active?.speak(messageId) ?? Promise.reject(new Error("not connected"));
}

/**
 * Connect the app's one host connection: `call`, `onEvent` and `onTick` at module level go
 * to it. This is the single-host API; {@link openConnection} opens one of many.
 */
export function connect(options: ConnectOptions): Promise<Connection> {
  return start(options, true).ready;
}

/**
 * Open a connection that is not the module-level one (plan 0055 D6: one per host profile).
 * `connection` is usable at once for subscriptions and `close`; `ready` settles on the
 * first `welcome` or on a refusal.
 */
export function openConnection(options: ConnectOptions): {
  connection: Connection;
  ready: Promise<Connection>;
} {
  return start(options, false);
}

type SocketListener = (event: Record<string, unknown>) => void;

/** A WebSocket-shaped adapter over EdgeWebRtcTransport for the shared connection loop. */
function edgeSocket(
  edge: EdgeConnectOptions,
  device: DeviceAuth,
  lastSeq: number,
  onVideoTrack: (stream: MediaStream) => void,
): WebSocket {
  const listeners = new Map<string, SocketListener[]>();
  const emit = (type: string, event: Record<string, unknown>): void => {
    for (const listener of [...(listeners.get(type) ?? [])]) {
      listener(event);
    }
  };
  let readyState = 0;
  let authenticated = false;
  const transport = new EdgeWebRtcTransport({
    edgeUrl: edge.edgeUrl,
    hostId: edge.hostId,
    deviceId: device.id,
    deviceKey: device.key,
    hostPubkey: device.hostPubkey,
    hostPubkeyFp: device.hostFp,
    lastSeq,
    caps: async () => [
      "agui_events",
      ...(await advertisedCaps().catch(() => [])),
    ],
    onFrame: (channel, text) => {
      if (channel === "rpc" || channel === "events") {
        emit("message", { data: text });
      }
    },
    onBinary: (data) => {
      emit("message", { data });
    },
    withVideo: true,
    onVideoTrack,
    onOpen: () => {
      if (readyState === 0) {
        authenticated = true;
        readyState = 1;
        emit("open", {});
      }
    },
    onFallback: (reason) => {
      readyState = 3;
      if (reason === "identity_changed") {
        emit("close", { code: 4001, reason });
      } else if (reason === "revoked") {
        emit("close", { code: 4003, reason });
      } else if (reason === "unauthorized") {
        emit("close", { code: 4001, reason });
      } else {
        emit("close", { code: 1011, reason });
      }
    },
  });
  const adapter = {
    get readyState(): number {
      return readyState;
    },
    get bufferedAmount(): number {
      return transport.bufferedAmount;
    },
    get sevnEdgeVerified(): boolean {
      return authenticated;
    },
    set binaryType(_value: string) {},
    addEventListener(type: string, listener: SocketListener): void {
      const list = listeners.get(type) ?? [];
      list.push(listener);
      listeners.set(type, list);
    },
    removeEventListener(type: string, listener: SocketListener): void {
      const list = listeners.get(type);
      if (list === undefined) return;
      const index = list.indexOf(listener);
      if (index >= 0) list.splice(index, 1);
    },
    send(data: string | ArrayBuffer): void {
      if (readyState !== 1) {
        return;
      }
      if (typeof data === "string") {
        transport.sendRpc(data);
      } else {
        transport.sendBinary(data);
      }
    },
    close(): void {
      readyState = 3;
      transport.close();
    },
  };
  queueMicrotask(() => {
    void transport.start();
  });
  return adapter as unknown as WebSocket;
}

function edgeVerified(socket: WebSocket): boolean {
  return (
    (socket as WebSocket & { sevnEdgeVerified?: unknown }).sevnEdgeVerified ===
    true
  );
}

function start(
  options: ConnectOptions,
  global: boolean,
): { connection: Connection; ready: Promise<Connection> } {
  const url = options.url;
  const token = options.token;
  const device = options.device;
  const edge = options.edge;
  const preferDirect =
    edge !== undefined && device !== undefined && options.preferDirect === true;
  let directFirst = preferDirect;
  let lastSeq = options.lastSeq ?? 0;
  let nextSeq = lastSeq + 1;
  // Only the first welcome may skip ahead to the host's seq. After a
  // reconnect, a zero cursor still means "replay from the start": events can
  // land while we are offline, before we ever saw one.
  let welcomed = false;
  let backoff = INITIAL_BACKOFF_MS;
  let status: Status = "connecting";
  let socket: WebSocket | null = null;
  let timer: ReturnType<typeof setTimeout> | undefined;
  let connectTimer: ReturnType<typeof setTimeout> | undefined;
  let stopped = false;
  let settled = false;
  let reconnecting = false;
  let catchingUp: Promise<void> | null = null;
  let catchUpAgain = false;
  let stopCaps: () => void = () => undefined;
  let capsVersion = 0;
  let linkTransport: WebRtcTransport | null = null;
  let linkActive = false;
  let usingEdgeTransport = false;
  let linkAttempted = false;
  let linkAllowed = false;
  let linkRetryTimer: ReturnType<typeof setTimeout> | undefined;
  let screenVideoWanted = false;
  let linkTransportHasVideo = false;
  let linkDraining = false;
  const linkDrainWaiters: Array<() => void> = [];
  let screenVideoSwitch: Promise<void> | null = null;
  const activeDeviceCalls = new Map<string, "link" | "ws">();
  let linkWaiters: Array<{
    resolve: () => void;
    reject: (error: Error) => void;
  }> = [];
  const deviceCalls = deviceLink((params) => request("device.upload", params));
  let nextId = 1;
  const buffered = new Map<number, ProtocolEvent>();
  let pending = new Map<string, Pending>();
  const voice = new VoiceFrames();
  const screencast = new ScreencastFrames();
  let latestScreenVideo: MediaStream | null = null;
  const eventHandlers: Array<(event: ProtocolEvent) => void> = [];
  const screenVideoHandlers: ScreenVideoHandler[] = [];
  const statusHandlers: Array<(next: Status) => void> =
    options.onStatus === undefined ? [] : [options.onStatus];
  // D6: a paired device trusts a socket only once its challenge verified against the pinned
  // key. A loopback dial reaches this machine's own host, which skips the challenge (D4).
  // Edge sockets verify internally in EdgeWebRtcTransport; the adapter marker below keeps
  // this outer welcome guard active for them as defense-in-depth too.
  const challengeRequired = device !== undefined && !dialsLoopback(url);
  let verified: WebSocket | null = null;
  const tickHandlers = new Map<
    string,
    Array<(data: Record<string, unknown>) => void>
  >();

  let resolveReady: (connection: Connection) => void = () => undefined;
  let rejectReady: (error: Error) => void = () => undefined;
  const ready = new Promise<Connection>((resolve, reject) => {
    resolveReady = resolve;
    rejectReady = reject;
  });

  const connection: Connection = {
    call(method, params) {
      return request(method, params);
    },
    onScreencast(handler) {
      return screencast.subscribe(handler);
    },
    onScreenVideo(handler) {
      screenVideoHandlers.push(handler);
      if (latestScreenVideo !== null) handler(latestScreenVideo);
      return () => {
        const index = screenVideoHandlers.indexOf(handler);
        if (index >= 0) screenVideoHandlers.splice(index, 1);
      };
    },
    async enableScreenVideo() {
      if (stopped || status !== "connected") {
        throw new Error("not connected");
      }
      if (!linkAllowed) {
        throw new Error(
          "Screen video requires the sevn-link transport on the host",
        );
      }
      if (usingEdgeTransport) {
        screenVideoWanted = true;
        return;
      }
      if ((options.transport ?? "auto") !== "auto") {
        throw new Error("Screen video requires the WebRTC transport");
      }
      if (
        linkActive &&
        !linkDraining &&
        linkTransport?.isOpen === true &&
        linkTransportHasVideo
      ) {
        return;
      }
      if (screenVideoSwitch !== null) {
        await screenVideoSwitch;
        return;
      }
      const attempt = switchToScreenVideo();
      screenVideoSwitch = attempt;
      try {
        await attempt;
      } catch (error) {
        if (
          !(
            linkActive &&
            !linkDraining &&
            linkTransport?.isOpen === true &&
            linkTransportHasVideo
          )
        ) {
          screenVideoWanted = false;
        }
        throw error;
      } finally {
        if (screenVideoSwitch === attempt) {
          screenVideoSwitch = null;
        }
      }
    },
    async transcribe(botId, audio, agentId) {
      const current = socket;
      if (current === null || status !== "connected")
        throw new Error("not connected");
      const stream_id = uuidv7();
      await uploadVoice(current, stream_id, audio);
      if (current !== socket) throw new Error("Voice upload was interrupted.");
      return request("voice.transcribe", {
        bot_id: botId,
        stream_id,
        ...(agentId === undefined ? {} : { agent_id: agentId }),
      });
    },
    async speak(messageId) {
      const { stream_id } = await request("voice.speak", {
        message_id: messageId,
      });
      return voice.finish(stream_id);
    },
    onEvent(handler) {
      eventHandlers.push(handler);
    },
    offEvent(handler) {
      const index = eventHandlers.indexOf(handler);
      if (index >= 0) {
        eventHandlers.splice(index, 1);
      }
    },
    onTick(kind, handler) {
      const list = tickHandlers.get(kind) ?? [];
      list.push(handler);
      tickHandlers.set(kind, list);
    },
    offTick(kind, handler) {
      const list = tickHandlers.get(kind);
      if (list === undefined) {
        return;
      }
      const next = list.filter((item) => item !== handler);
      if (next.length === 0) {
        tickHandlers.delete(kind);
        return;
      }
      tickHandlers.set(kind, next);
    },
    onStatus(handler) {
      statusHandlers.push(handler);
      handler(status);
    },
    close() {
      stopped = true;
      settleLinkWaiters(new Error("closed"));
      stopCaps();
      if (linkRetryTimer !== undefined) {
        clearTimeout(linkRetryTimer);
        linkRetryTimer = undefined;
      }
      linkTransport?.close();
      linkTransport = null;
      linkActive = false;
      linkTransportHasVideo = false;
      linkDraining = false;
      activeDeviceCalls.clear();
      deviceCalls.dropAll();
      notifyLinkDrain();
      if (timer !== undefined) {
        clearTimeout(timer);
        timer = undefined;
      }
      if (connectTimer !== undefined) {
        clearTimeout(connectTimer);
        connectTimer = undefined;
      }
      const current = socket;
      socket = null;
      rejectPending(new Error("closed"));
      if (
        current !== null &&
        current.readyState !== WebSocket.CLOSING &&
        current.readyState !== WebSocket.CLOSED
      ) {
        current.close();
      }
      if (active === connection) {
        active = null;
        setActiveStatus("idle");
      }
      if (stopInflight === stop) {
        stopInflight = null;
      }
      dropScreenVideo();
      fail(new Error("closed"));
    },
  };

  const stop = (): void => {
    connection.close();
  };
  if (global) {
    stopInflight = stop;
    active = connection;
    attachListeners(connection);
    connection.onStatus((next) => {
      if (active === connection) {
        setActiveStatus(next);
      }
    });
  }
  // A rejection nobody awaits (a host-side refusal after `close`) is not an error.
  ready.catch(() => undefined);
  stopCaps = onCapsChange(() => {
    void sendCaps();
  });
  openSocket();
  return { connection, ready };

  function emitStatus(next: Status): void {
    status = next;
    for (const handler of statusHandlers) {
      handler(next);
    }
  }

  function succeed(): void {
    if (settled) {
      return;
    }
    if (connectTimer !== undefined) {
      clearTimeout(connectTimer);
      connectTimer = undefined;
    }
    settled = true;
    resolveReady(connection);
  }

  function fail(error: Error): void {
    if (settled) {
      return;
    }
    settled = true;
    rejectReady(error);
  }

  /**
   * The peer connection is gone, so its video is too. A closed view keeps the stream: a
   * link delivers its one video track once, and the next view on that link needs it.
   */
  function dropScreenVideo(): void {
    if (latestScreenVideo === null) return;
    latestScreenVideo = null;
    for (const handler of [...screenVideoHandlers]) handler(null);
  }

  /** Stop for good: a refusal the client must not retry. */
  function halt(error: Error, next: Status): void {
    stopped = true;
    stopCaps();
    activeDeviceCalls.clear();
    deviceCalls.dropAll();
    if (timer !== undefined) {
      clearTimeout(timer);
      timer = undefined;
    }
    if (connectTimer !== undefined) {
      clearTimeout(connectTimer);
      connectTimer = undefined;
    }
    const current = socket;
    socket = null;
    rejectPending(error);
    if (
      current !== null &&
      current.readyState !== WebSocket.CLOSING &&
      current.readyState !== WebSocket.CLOSED
    ) {
      current.close();
    }
    emitStatus(next);
    dropScreenVideo();
    fail(error);
  }

  function dial(
    preferDirect: boolean,
  ): { socket: WebSocket; direct: boolean } | null {
    if (preferDirect && edge !== undefined && device !== undefined) {
      try {
        return { socket: new WebSocket(url), direct: true };
      } catch {
        directFirst = false;
      }
    }
    try {
      if (edge !== undefined && device !== undefined) {
        return {
          socket: edgeSocket(edge, device, lastSeq, (stream) => {
            latestScreenVideo = stream;
            for (const handler of [...screenVideoHandlers]) handler(stream);
          }),
          direct: false,
        };
      }
      return { socket: new WebSocket(url), direct: false };
    } catch (error) {
      // A connect-src violation surfaces as a SecurityError from the constructor.
      if (error instanceof DOMException && error.name === "SecurityError") {
        halt(new CspBlocked(originOf(url)), "blocked");
      } else {
        halt(
          error instanceof Error ? error : new Error(String(error)),
          "blocked",
        );
      }
      return null;
    }
  }

  async function answerChallenge(
    target: WebSocket,
    auth: DeviceAuth,
    frame: Record<string, unknown>,
  ): Promise<void> {
    const nonce = frame.nonce;
    const hostSig = frame.host_sig;
    const origin = originOf(url);
    // D6: the challenge must verify against the pinned key, and the pinned key must match
    // the pinned fingerprint. Anything else is a hard error: no auth, no re-pin, no retry.
    let trusted = false;
    if (typeof nonce === "string" && typeof hostSig === "string") {
      const pinnedFp = await fingerprint(auth.hostPubkey).catch(() => null);
      trusted =
        pinnedFp === auth.hostFp &&
        (await verifyChallenge(auth.hostPubkey, nonce, origin, hostSig));
    }
    if (stopped || socket !== target) {
      return;
    }
    if (!trusted || typeof nonce !== "string") {
      halt(new HostIdentityChanged(), "identity_changed");
      return;
    }
    let deviceSig: string;
    try {
      deviceSig = await signAuth(auth.key, nonce, origin, auth.hostFp);
    } catch (error) {
      if (!stopped && socket === target) {
        if (
          error instanceof KeyringLocked ||
          error instanceof KeyringUnavailable
        ) {
          // Not a refusal: redial with the normal backoff until the keyring is usable.
          socket = null;
          target.close();
          onClose(
            1000,
            error instanceof KeyringLocked
              ? "keyring_locked"
              : "keyring_unavailable",
          );
        } else {
          halt(new Unauthorized("device key cannot sign"), "unauthorized");
        }
      }
      return;
    }
    if (stopped || socket !== target) {
      return;
    }
    verified = target;
    target.send(JSON.stringify({ t: "auth", device_sig: deviceSig }));
  }

  function openSocket(): void {
    if (stopped) {
      return;
    }
    const opened = dial(
      edge !== undefined && device !== undefined && directFirst,
    );
    if (opened === null) {
      return;
    }
    const { socket: next, direct } = opened;
    usingEdgeTransport = edge !== undefined && device !== undefined && !direct;
    socket = next;
    next.binaryType = "arraybuffer";
    if (connectTimer !== undefined) {
      clearTimeout(connectTimer);
    }
    connectTimer = setTimeout(
      () => {
        connectTimer = undefined;
        if (stopped || socket !== next) {
          return;
        }
        socket = null;
        if (direct) {
          directFirst = false;
        }
        next.close();
        onClose(1006);
      },
      direct ? DIRECT_FALLBACK_TIMEOUT_MS : CONNECT_TIMEOUT_MS,
    );
    next.addEventListener("open", () => {
      if (socket !== next) {
        return;
      }
      if (edge !== undefined && !direct) {
        // The edge transport already completed the DTLS-bound hello/challenge/auth.
        return;
      }
      // D2: hello carries the device capabilities this browser offers right now.
      void advertisedCaps()
        .catch(() => [])
        .then(async (deviceCaps) => {
          if (socket === next && next.readyState === WebSocket.OPEN) {
            sendHello(next, ["agui_events", ...deviceCaps]);
          }
        });
    });
    next.addEventListener("message", (event) => {
      if (socket !== next) {
        return;
      }
      if (event.data instanceof ArrayBuffer) {
        if (status === "connected" && !screencast.append(event.data))
          voice.append(event.data);
        return;
      }
      onMessage(next, messageText(event));
    });
    next.addEventListener("close", (event) => {
      if (socket !== next) {
        return;
      }
      socket = null;
      const reason = (event as { reason?: unknown }).reason;
      const code = closeCode(event);
      if (direct) {
        if (code !== 4001 && code !== 4002 && code !== 4003) {
          directFirst = false;
        }
      } else if (edge !== undefined) {
        if (reason === "identity_changed") {
          halt(new HostIdentityChanged(), "identity_changed");
          return;
        }
        if (reason === "keyring_locked" || reason === "keyring_unavailable") {
          // Signing happens in the edge peer hello too; keep the keyring diagnosis and
          // redial with backoff until the Secret Service is usable (plan 0072 F3).
          onClose(1000, reason);
          return;
        }
        if (
          typeof reason === "string" &&
          EDGE_UNREACHABLE_REASONS.has(reason)
        ) {
          // Show the documented WebRTC diagnosis while the normal backoff keeps retrying;
          // `connected` clears it without a reload.
          onClose(1011, "edge_unreachable");
          return;
        }
      }
      onClose(code);
    });
  }

  function sendHello(next: WebSocket, caps: string[]): void {
    if (device !== undefined) {
      // A paired device: the host answers with a `challenge` (D3), never a token.
      next.send(
        JSON.stringify({
          t: "hello",
          proto: [1, 1],
          client: "web",
          device: device.id,
          origin: originOf(url),
          last_seq: lastSeq,
          caps,
        }),
      );
      return;
    }
    next.send(
      JSON.stringify({
        t: "hello",
        proto: [1, 1],
        client: "web",
        device: "dev_web",
        last_seq: lastSeq,
        caps,
      }),
    );
    if (token) {
      next.send(JSON.stringify({ t: "auth", token }));
    }
  }

  /** D2: a toggle or permission change after `welcome` is sent as `device.caps`. */
  async function sendCaps(): Promise<void> {
    capsVersion += 1;
    const mine = capsVersion;
    const target = socket;
    if (stopped || target === null || status !== "connected") {
      return;
    }
    const caps = await advertisedCaps().catch(() => null);
    if (
      caps === null ||
      mine !== capsVersion ||
      socket !== target ||
      status !== "connected" ||
      target.readyState !== WebSocket.OPEN
    ) {
      return;
    }
    target.send(JSON.stringify({ t: "device.caps", caps }));
  }

  function onMessage(from: WebSocket, text: string): void {
    let frame: Record<string, unknown>;
    try {
      const parsed: unknown = JSON.parse(text);
      if (!isRecord(parsed)) {
        return;
      }
      frame = parsed;
    } catch {
      return;
    }
    if (frame.t === "challenge") {
      if (device !== undefined) {
        void answerChallenge(from, device, frame);
      } else {
        halt(
          new Unauthorized("Pair with this host or log in to continue"),
          "unauthorized",
        );
      }
      return;
    }
    if (
      challengeRequired &&
      verified !== from &&
      !(edge !== undefined && edgeVerified(from))
    ) {
      if (frame.t === "welcome") {
        halt(new HostIdentityChanged(), "identity_changed");
      }
      return;
    }
    if (frame.t === "welcome") {
      if (connectTimer !== undefined) {
        clearTimeout(connectTimer);
        connectTimer = undefined;
      }
      backoff = INITIAL_BACKOFF_MS;
      emitStatus("connected");
      succeed();
      const hostSeq =
        typeof frame.host_seq === "number" ? frame.host_seq : lastSeq;
      if (hostSeq < lastSeq) {
        lastSeq = 0;
        nextSeq = 1;
        buffered.clear();
      } else if (!welcomed && lastSeq === 0 && hostSeq > 0) {
        lastSeq = hostSeq;
        nextSeq = hostSeq + 1;
      }
      welcomed = true;
      void catchUp(lastSeq).catch(() => undefined);
      if (Array.isArray(frame.caps) && frame.caps.includes("link")) {
        linkAllowed = true;
      }
      maybeStartLink();
      return;
    }
    if (
      (frame.t === "stream.open" || frame.t === "stream.close") &&
      status === "connected"
    ) {
      if (!screencast.control(frame)) voice.control(frame);
      return;
    }
    if (frame.t === "device.call") {
      // D4: the answer goes back on the socket the call came in on.
      const callId = typeof frame.call_id === "string" ? frame.call_id : null;
      if (callId !== null) {
        activeDeviceCalls.set(callId, "ws");
      }
      deviceCalls.answer(frame, (text) => {
        if (socket === from && from.readyState === WebSocket.OPEN) {
          from.send(text);
        }
        forgetActiveDeviceCall(callId);
      });
      return;
    }
    if (frame.t === "device.cancel") {
      if (typeof frame.call_id === "string") {
        forgetActiveDeviceCall(frame.call_id);
      }
      deviceCalls.cancel(frame);
      return;
    }
    if (frame.t === "res") {
      settleResponse(frame);
      return;
    }
    if (frame.t === "evt") {
      acceptEvent(frame);
      return;
    }
    if (frame.t === "tick") {
      acceptTick(frame);
    }
  }

  /** `waiting` is the status shown until the next dial (a locked keyring keeps its own). */
  function onClose(code: number, waiting: Status = "reconnecting"): void {
    if (connectTimer !== undefined) {
      clearTimeout(connectTimer);
      connectTimer = undefined;
    }
    clearLinkRetry();
    if (linkTransport !== null) {
      linkTransport.close();
      linkTransport = null;
    }
    linkTransportHasVideo = false;
    linkDraining = false;
    activeDeviceCalls.clear();
    if (linkActive) {
      linkActive = false;
      emitLocalEvent("transport.fallback", { reason: "ws_closed" });
    }
    dropScreenVideo();
    linkAttempted = false;
    linkAllowed = false;
    settleLinkWaiters(new Error("connection closed"));
    deviceCalls.dropAll();
    rejectPending(new Error("closed"));
    notifyLinkDrain();
    if (stopped) {
      return;
    }
    if (code === 1002 && !welcomed && device === undefined && !token) {
      halt(
        new Unauthorized("Pair with this host or log in to continue"),
        "unauthorized",
      );
      return;
    }
    if (code === 4001 || code === 4002 || code === 4003) {
      const error = code === 4002 ? new IncompatibleHost() : new Unauthorized();
      emitStatus(code === 4002 ? "incompatible" : "unauthorized");
      fail(error);
      stopped = true;
      return;
    }
    // A slow-consumer close does not acknowledge queued or replayed events.
    // Reconnect from the last contiguous event actually delivered.
    if (reconnecting) {
      return;
    }
    reconnecting = true;
    emitStatus(waiting);
    const wait = backoff;
    backoff = Math.min(backoff * 2, MAX_BACKOFF_MS);
    timer = setTimeout(() => {
      timer = undefined;
      reconnecting = false;
      openSocket();
    }, wait);
  }

  function request<M extends MethodName>(
    method: M,
    params: MethodParams[M],
  ): Promise<MethodResult[M]> {
    const current = socket;
    const uploadParams: Record<string, unknown> | null = isRecord(params)
      ? (params as Record<string, unknown>)
      : null;
    const uploadCallId = uploadParams?.call_id;
    const boundToLink =
      method === "device.upload" &&
      typeof uploadCallId === "string" &&
      activeDeviceCalls.get(uploadCallId) === "link";
    const useLink =
      (!linkDraining || boundToLink) &&
      linkActive &&
      linkTransport?.isOpen === true;
    if (
      !useLink &&
      (current === null || current.readyState !== WebSocket.OPEN)
    ) {
      return Promise.reject(new Error("not connected"));
    }
    const id = String(nextId);
    nextId += 1;
    const body = withOpId(method, params);
    const promise = new Promise<MethodResult[M]>((resolve, reject) => {
      pending.set(id, {
        resolve: (value) => {
          resolve(value as MethodResult[M]);
        },
        reject,
        transport: "ws",
      });
    });
    const framed = JSON.stringify({ t: "req", id, m: method, p: body });
    if (useLink && linkTransport?.sendRpc(framed) === true) {
      const waiter = pending.get(id);
      if (waiter !== undefined) {
        waiter.transport = "link";
      }
      return promise;
    }
    if (current === null || current.readyState !== WebSocket.OPEN) {
      pending.delete(id);
      return Promise.reject(new Error("not connected"));
    }
    current.send(framed);
    return promise;
  }

  function rejectLinkPending(error: Error): void {
    for (const [id, waiter] of [...pending]) {
      if (waiter.transport !== "link") {
        continue;
      }
      pending.delete(id);
      waiter.reject(error);
    }
    notifyLinkDrain();
  }

  function emitLocalEvent(kind: string, data: Record<string, unknown>): void {
    const event: ProtocolEvent = { s: 0, k: kind, d: data };
    for (const handler of [...eventHandlers]) {
      handler(event);
    }
  }

  function handleLinkFrame(text: string): void {
    let frame: Record<string, unknown>;
    try {
      const parsed: unknown = JSON.parse(text);
      if (!isRecord(parsed)) {
        return;
      }
      frame = parsed;
    } catch {
      return;
    }
    if (frame.t === "res") {
      settleResponse(frame);
      return;
    }
    if (frame.t === "evt") {
      acceptEvent(frame);
      return;
    }
    if (frame.t === "tick") {
      acceptTick(frame);
      return;
    }
    if (frame.t === "stream.open" || frame.t === "stream.close") {
      if (!screencast.control(frame)) voice.control(frame);
      return;
    }
    if (frame.t === "device.call") {
      const callId = typeof frame.call_id === "string" ? frame.call_id : null;
      if (callId !== null) {
        activeDeviceCalls.set(callId, "link");
      }
      deviceCalls.answer(frame, (reply) => {
        if (linkActive && linkTransport?.sendRpc(reply) === true) {
          forgetActiveDeviceCall(callId);
          return;
        }
        if (socket !== null && socket.readyState === WebSocket.OPEN) {
          socket.send(reply);
        }
        forgetActiveDeviceCall(callId);
      });
      return;
    }
    if (frame.t === "device.cancel") {
      if (typeof frame.call_id === "string") {
        forgetActiveDeviceCall(frame.call_id);
      }
      deviceCalls.cancel(frame);
    }
  }

  function settleLinkWaiters(error?: Error): void {
    const waiters = linkWaiters;
    linkWaiters = [];
    for (const waiter of waiters) {
      if (error === undefined) {
        waiter.resolve();
      } else {
        waiter.reject(error);
      }
    }
  }

  function clearLinkRetry(): void {
    if (linkRetryTimer !== undefined) {
      clearTimeout(linkRetryTimer);
      linkRetryTimer = undefined;
    }
  }

  function forgetActiveDeviceCall(callId: string | null): void {
    if (callId !== null && activeDeviceCalls.delete(callId)) {
      notifyLinkDrain();
    }
  }

  function clearLinkDeviceCalls(): void {
    const active: string[] = [];
    for (const [callId, side] of activeDeviceCalls) {
      if (side === "link") {
        active.push(callId);
      }
    }
    if (active.length === 0) {
      return;
    }
    for (const callId of active) {
      activeDeviceCalls.delete(callId);
    }
    for (const callId of active) {
      deviceCalls.cancel({ call_id: callId });
    }
    notifyLinkDrain();
  }

  function linkHasPendingWork(): boolean {
    // A device call that came in over the WebSocket does not use the link.
    if ([...activeDeviceCalls.values()].includes("link")) {
      return true;
    }
    for (const waiter of pending.values()) {
      if (waiter.transport === "link") {
        return true;
      }
    }
    return false;
  }

  function notifyLinkDrain(): void {
    for (const wake of [...linkDrainWaiters]) {
      wake();
    }
  }

  function waitForLinkDrain(timeoutMs: number): Promise<boolean> {
    return new Promise((resolve) => {
      if (!linkHasPendingWork()) {
        resolve(true);
        return;
      }
      let settled = false;
      let timer: ReturnType<typeof setTimeout> | undefined;
      const finish = (idle: boolean) => {
        if (settled) {
          return;
        }
        settled = true;
        if (timer !== undefined) {
          clearTimeout(timer);
        }
        const index = linkDrainWaiters.indexOf(check);
        if (index >= 0) {
          linkDrainWaiters.splice(index, 1);
        }
        resolve(idle);
      };
      const check = () => {
        if (!linkHasPendingWork()) {
          finish(true);
        }
      };
      timer = setTimeout(() => finish(false), Math.max(0, timeoutMs));
      linkDrainWaiters.push(check);
    });
  }

  function waitForLinkOpen(): Promise<void> {
    return new Promise<void>((resolve, reject) => {
      linkWaiters.push({ resolve, reject });
    });
  }

  function screenVideoBusyError(): Error {
    return new Error(
      "Screen video needs to reconnect the WebRTC link, but it is still busy with active work. " +
        "Your work is still running; try again in a moment.",
    );
  }

  async function switchToScreenVideo(): Promise<void> {
    clearLinkRetry();
    if (
      !linkActive &&
      linkAttempted &&
      linkTransport !== null &&
      linkTransportHasVideo
    ) {
      await waitForLinkOpen();
      if (!linkActive || !linkTransportHasVideo) {
        throw new Error("Screen video transport is unavailable");
      }
      return;
    }
    const old = linkTransport;
    const oldIsOpen = old !== null && linkActive && old.isOpen;
    if (oldIsOpen && old !== null) {
      linkDraining = true;
      try {
        const timeoutMs = options.screenVideoDrainMs ?? SCREEN_VIDEO_DRAIN_MS;
        const deadline = Date.now() + Math.max(0, timeoutMs);
        for (;;) {
          if (stopped || status !== "connected") {
            throw new Error(
              stopped
                ? "closed"
                : "connection closed while preparing screen video",
            );
          }
          if (linkTransport !== old || !linkActive || !old.isOpen) {
            throw new Error(
              "Screen video link changed while preparing the switch; try again",
            );
          }
          if (!linkHasPendingWork()) {
            break;
          }
          const remaining = deadline - Date.now();
          if (remaining <= 0) {
            throw screenVideoBusyError();
          }
          await waitForLinkDrain(remaining);
        }
      } finally {
        linkDraining = false;
        notifyLinkDrain();
      }
    }
    if (linkTransport !== null || linkAttempted) {
      const oldTransport = linkTransport;
      linkTransport = null;
      linkActive = false;
      linkTransportHasVideo = false;
      linkAttempted = false;
      linkDraining = false;
      oldTransport?.closeLocal();
      notifyLinkDrain();
      await request("link.close", {}).catch(() => undefined);
      if (stopped) {
        throw new Error("closed");
      }
      if (status !== "connected") {
        throw new Error("connection closed while preparing screen video");
      }
    }
    if (stopped || status !== "connected") {
      throw new Error(
        stopped ? "closed" : "Screen video transport is unavailable",
      );
    }
    if (!linkAllowed) {
      throw new Error(
        "Screen video requires the sevn-link transport on the host",
      );
    }
    screenVideoWanted = true;
    const opened = waitForLinkOpen();
    linkAttempted = false;
    maybeStartLink();
    if (linkTransport === null) {
      throw new Error("Screen video transport is unavailable");
    }
    await opened;
    if (!linkActive || !linkTransportHasVideo) {
      throw new Error("Screen video transport is unavailable");
    }
  }

  function scheduleLinkRetry(): void {
    if (
      stopped ||
      !linkAllowed ||
      status !== "connected" ||
      linkActive ||
      linkTransport !== null ||
      linkRetryTimer !== undefined
    ) {
      return;
    }
    linkRetryTimer = setTimeout(() => {
      linkRetryTimer = undefined;
      if (
        stopped ||
        !linkAllowed ||
        status !== "connected" ||
        linkActive ||
        linkTransport !== null
      ) {
        return;
      }
      linkAttempted = false;
      maybeStartLink();
    }, 1000);
  }

  function maybeStartLink(): void {
    if (
      usingEdgeTransport ||
      (edge !== undefined && !screenVideoWanted) ||
      linkAttempted ||
      linkActive ||
      linkTransport !== null ||
      linkDraining ||
      stopped ||
      !linkAllowed ||
      (options.transport ?? "auto") !== "auto"
    ) {
      return;
    }
    clearLinkRetry();
    linkAttempted = true;
    const withVideo = screenVideoWanted;
    const transport = new WebRtcTransport({
      withVideo,
      call: async (method, params) => {
        if (method === "link.offer") {
          return (await request("link.offer", {
            sdp: String(params.sdp ?? ""),
          })) as unknown as Record<string, unknown>;
        }
        if (method === "link.candidate") {
          return (await request(
            "link.candidate",
            params as MethodParams["link.candidate"],
          )) as unknown as Record<string, unknown>;
        }
        return (await request("link.close", {})) as unknown as Record<
          string,
          unknown
        >;
      },
      onRpcText: handleLinkFrame,
      onEventsText: handleLinkFrame,
      onFilesBinary: (data) => {
        if (status === "connected" && !screencast.append(data)) {
          voice.append(data);
        }
      },
      onVideoTrack: (stream) => {
        latestScreenVideo = stream;
        for (const handler of [...screenVideoHandlers]) handler(stream);
      },
      onOpen: () => {
        linkActive = true;
        linkTransportHasVideo = withVideo;
        emitLocalEvent("transport.webrtc", { transport: "webrtc" });
        settleLinkWaiters();
        notifyLinkDrain();
      },
      onFallback: (reason) => {
        const wasActive = linkActive;
        linkActive = false;
        linkTransport = null;
        linkTransportHasVideo = false;
        linkDraining = false;
        linkAttempted = false;
        clearLinkDeviceCalls();
        rejectLinkPending(
          new ProtocolError("transport_fallback", "WebRTC link closed"),
        );
        dropScreenVideo();
        emitLocalEvent("transport.fallback", { reason });
        settleLinkWaiters(
          new Error(`Screen video link unavailable: ${reason}`),
        );
        notifyLinkDrain();
        if (wasActive) {
          scheduleLinkRetry();
        }
      },
      ...(options.iceTimeoutMs === undefined
        ? {}
        : { iceTimeoutMs: options.iceTimeoutMs }),
    });
    linkTransport = transport;
    linkTransportHasVideo = withVideo;
    void transport.start();
  }

  function settleResponse(frame: Record<string, unknown>): void {
    const id = frame.id;
    if (typeof id !== "string" && typeof id !== "number") {
      return;
    }
    const waiter = pending.get(String(id));
    if (waiter === undefined) {
      return;
    }
    pending.delete(String(id));
    notifyLinkDrain();
    if (isRecord(frame.e)) {
      const code = frame.e.code;
      const message = frame.e.message;
      const data = isRecord(frame.e.data) ? frame.e.data : undefined;
      waiter.reject(
        new ProtocolError(
          typeof code === "string" ? code : "protocol_error",
          typeof message === "string" ? message : "request failed",
          data,
        ),
      );
      return;
    }
    waiter.resolve(isRecord(frame.r) ? frame.r : {});
  }

  function acceptEvent(frame: Record<string, unknown>): void {
    const seq = frame.s;
    const kind = frame.k;
    const data = frame.d;
    if (
      typeof seq !== "number" ||
      typeof kind !== "string" ||
      !isRecord(data)
    ) {
      return;
    }
    if (seq < nextSeq) {
      return;
    }
    if (seq > nextSeq) {
      void catchUp(lastSeq).catch(() => undefined);
    }
    buffered.set(seq, normalizeEvent({ s: seq, k: kind, d: data }));
    if (buffered.size > EVENT_BUFFER_CAP) {
      buffered.clear();
      void catchUp(lastSeq).catch(() => undefined);
      return;
    }
    while (buffered.has(nextSeq)) {
      const event = buffered.get(nextSeq);
      buffered.delete(nextSeq);
      if (event === undefined) {
        break;
      }
      nextSeq += 1;
      lastSeq = event.s;
      for (const handler of eventHandlers) {
        handler(event);
      }
    }
  }

  function acceptTick(frame: Record<string, unknown>): void {
    const kind = frame.k;
    const data = frame.d;
    if (typeof kind !== "string" || !isRecord(data)) {
      return;
    }
    const legacy = kind === "TEXT_MESSAGE_CONTENT" ? "turn.delta" : kind;
    for (const handler of tickHandlers.get(legacy) ?? []) {
      handler(data);
    }
  }

  function catchUp(start: number): Promise<void> {
    if (catchingUp !== null) {
      catchUpAgain = true;
      return catchingUp;
    }
    const flight = replay(start).finally(() => {
      if (catchingUp === flight) catchingUp = null;
    });
    catchingUp = flight;
    return flight;
  }

  async function replay(start: number): Promise<void> {
    let seq = start;
    for (;;) {
      if (stopped) {
        return;
      }
      catchUpAgain = false;
      let page: MethodResult["sync.since"];
      try {
        page = await request("sync.since", { seq, limit: SYNC_LIMIT });
      } catch (error) {
        if (
          error instanceof ProtocolError &&
          error.code === "resync_required" &&
          typeof error.data?.min_seq === "number"
        ) {
          const minSeq = error.data.min_seq;
          lastSeq = Math.max(0, minSeq - 1);
          nextSeq = minSeq;
          buffered.clear();
          seq = lastSeq;
          continue;
        }
        throw error;
      }
      if (
        page.more === true &&
        typeof page.next_seq === "number" &&
        page.next_seq > seq
      ) {
        seq = page.next_seq;
        continue;
      }
      if (catchUpAgain) {
        seq = lastSeq;
        continue;
      }
      return;
    }
  }

  function rejectPending(error: Error): void {
    voice.clear();
    screencast.clear();
    const waiting = pending;
    pending = new Map();
    for (const waiter of waiting.values()) {
      waiter.reject(error);
    }
    notifyLinkDrain();
  }
}

function withOpId(method: string, params: object): Record<string, unknown> {
  const body: Record<string, unknown> = { ...params };
  if (!isMutating(method)) {
    return body;
  }
  const opId = body.op_id;
  if (typeof opId === "string" && opId.length > 0) {
    return body;
  }
  body.op_id = uuidv7();
  return body;
}

function isMutating(method: string): boolean {
  if (!Object.hasOwn(methods, method)) {
    return false;
  }
  return methods[method as MethodName].mutating;
}

function uuidv7(): string {
  const bytes = new Uint8Array(16);
  crypto.getRandomValues(bytes);
  const timestamp = BigInt(Date.now());
  bytes[0] = Number((timestamp >> 40n) & 0xffn);
  bytes[1] = Number((timestamp >> 32n) & 0xffn);
  bytes[2] = Number((timestamp >> 24n) & 0xffn);
  bytes[3] = Number((timestamp >> 16n) & 0xffn);
  bytes[4] = Number((timestamp >> 8n) & 0xffn);
  bytes[5] = Number(timestamp & 0xffn);
  bytes[6] = (bytes[6] & 0x0f) | 0x70;
  bytes[8] = (bytes[8] & 0x3f) | 0x80;
  const hex = Array.from(bytes, (byte) =>
    byte.toString(16).padStart(2, "0"),
  ).join("");
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
}

function normalizeEvent(event: ProtocolEvent): ProtocolEvent {
  if (event.k === "RUN_STARTED" || event.k === "RUN_FINISHED") {
    return {
      ...event,
      k: event.k === "RUN_STARTED" ? "turn.started" : "turn.finished",
    };
  }
  if (event.k === "STATE_SNAPSHOT" || event.k === "STATE_DELTA") {
    return { ...event, k: "ui.surface" };
  }
  if (
    event.k === "CUSTOM" &&
    typeof event.d.name === "string" &&
    isRecord(event.d.value)
  ) {
    return { ...event, k: event.d.name, d: event.d.value };
  }
  return event;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/** The WebSocket URL's origin as dialled (`hello.origin`, signed in the handshake). */
function dialsLoopback(url: string): boolean {
  try {
    const host = new URL(url).hostname;
    return isLoopbackHost(host);
  } catch {
    return false;
  }
}

function originOf(url: string): string {
  try {
    return new URL(url).origin;
  } catch {
    return url;
  }
}
