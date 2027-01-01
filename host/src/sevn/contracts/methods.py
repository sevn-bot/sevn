"""Method registry types (D10, D13)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator

from sevn.contracts.devices import (
    DeviceGrantParams,
    DeviceGrantRecord,
    DeviceGrantRevokeParams,
    DeviceGrantsListParams,
    DeviceGrantsListResult,
    DeviceUploadParams,
    DeviceUploadResult,
)
from sevn.contracts.errors import JsonObject
from sevn.contracts.host_control import (
    AuditListParams,
    AuditPage,
    ControlConfirmParams,
    ControlConfirmResult,
    ControlSetParams,
    FsGrant,
    FsGrantList,
    FsGrantListParams,
    FsGrantParams,
    FsRevokeParams,
    FsRevokeResult,
    ProfileResult,
)
from sevn.contracts.kinds import AccessName, ApprovalPolicy, NetworkFlag, RuntimeName
from sevn.contracts.mcp import (
    McpAddParams,
    McpAllowParams,
    McpDone,
    McpListParams,
    McpListResult,
    McpMutationParams,
    McpSecretRefsParams,
    McpSecretRefsResult,
    McpServerParams,
    McpTestResult,
    McpUpdateParams,
    OAuthCompleteParams,
    OAuthStartParams,
    OAuthStartResult,
    ServerRecord,
)
from sevn.contracts.panel import FilePreview, FilesList, HistoryParams, HistoryResult, WorkspacePath
from sevn.domain.agents import AgentRecord
from sevn.domain.bots import BotRecord
from sevn.domain.brief import FleetBrief
from sevn.domain.fleet import FleetOverview
from sevn.domain.jobs import MessageRecord
from sevn.domain.pending import PendingRecord
from sevn.domain.routines import MissedPolicy, RoutineRecord, TriggerKind
from sevn.domain.shares import ShareRecord
from sevn.identity.devices import DeviceRecord
from sevn.memory.store import MemoryRecord
from sevn.secrets.refs import NAME_PATTERN, SecretMetadata, SecretScope
from sevn.secrets.requests import Receipt


class EmptyParams(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SystemInfoParams(BaseModel):
    model_config = ConfigDict(extra="forbid")


class LinkConnStats(BaseModel):
    """One live WebRTC connection's metrics (plan 0065 D8)."""

    model_config = ConfigDict(extra="forbid")

    conn_id: str
    rtt_ms: float | None = None
    bytes_sent: int = 0
    bytes_received: int = 0
    candidate_type: str = "host"


class SystemCaps(BaseModel):
    """Capabilities ``system.info`` reports to every client (D14)."""

    model_config = ConfigDict(extra="forbid")

    allow_all: bool
    panel_methods: list[str] = Field(default_factory=list)
    # Plan 0060 D10/D13: the host `[computer_use] enabled` switch, and whether a
    # Wayland session limits the driver to X11/XWayland windows.
    computer_use: bool = False
    computer_use_wayland: bool = False
    # Plan 0065 D7: local WebRTC upgrade availability and the owner-only stats (D8).
    link: bool = False
    link_stats: list[LinkConnStats] | None = None


class LinkOfferParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sdp: str = Field(min_length=1)


class LinkOfferResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    answer_sdp: str
    candidates: list[str] = Field(default_factory=list)


class LinkCandidateParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    candidate: str = Field(min_length=1)
    sdp_mid: str | None = None
    sdp_mline_index: int | None = None


class LinkCloseParams(BaseModel):
    model_config = ConfigDict(extra="forbid")


class LinkOkResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ok: bool


type ScreenSourceName = Literal["host", "browser", "desktop"]
type ScreenMode = Literal["view", "control"]


class ActiveScreenSession(BaseModel):
    """A screen view that is open now, with the fields of a ``screen.session`` event."""

    model_config = ConfigDict(extra="forbid")

    session_id: str
    bot_id: str
    source: ScreenSourceName
    mode: ScreenMode
    control: bool


class SystemInfoResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    host_id: str
    version: str
    proto: int
    caps: SystemCaps
    host_pubkey_fp: str
    session_scope: Literal["owner", "member", "read_only"] = "read_only"
    # Plan 0075 D6: owner-only, so a client that reconnects can show who is viewing.
    screen_sessions: list[ActiveScreenSession] = Field(default_factory=list[ActiveScreenSession])


class SystemPingParams(BaseModel):
    """`op_id` is optional here; dispatch requires it when `mutating` is set (D11)."""

    model_config = ConfigDict(extra="forbid")

    note: str
    op_id: str | None = None


class SystemPingResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    seq: int


_SEQ_MAX = 2**63 - 1
_SYNC_PAGE_DEFAULT = 200
_SYNC_PAGE_MAX = 500


class SyncSinceParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    seq: int = Field(ge=0, le=_SEQ_MAX)
    limit: int = Field(default=_SYNC_PAGE_DEFAULT, ge=1, le=_SYNC_PAGE_MAX)


class SyncSinceResult(BaseModel):
    """Head of the log, plus the cursor for the next page of `evt` frames."""

    model_config = ConfigDict(extra="forbid")

    host_seq: int
    next_seq: int
    more: bool


class SandboxModeParams(BaseModel):
    """Owner confirm phrase for ``host.set_sandbox_mode`` (D14)."""

    model_config = ConfigDict(extra="forbid")

    mode: Literal["allow_all", "enforced"]
    confirm: str
    op_id: str | None = None


class SandboxModeResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["allow_all", "enforced"]


class BotsCreateParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    title: str | None = None
    scope: str | None = None
    instructions: str | None = None
    avatar: str | None = None
    runtime: RuntimeName | None = None
    model: str | None = None
    effort: str | None = None
    access: AccessName | None = None
    approval_policy: ApprovalPolicy | None = None
    folder_id: str | None = None
    notifications: bool = False
    reply_aloud: bool = False
    op_id: str | None = None


class BotsListParams(BaseModel):
    model_config = ConfigDict(extra="forbid")


class BotsListResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bots: list[BotRecord]


class BotsGetParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bot_id: str


class BotsUpdateParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bot_id: str
    name: str | None = None
    title: str | None = None
    scope: str | None = None
    instructions: str | None = None
    avatar: str | None = None
    runtime: RuntimeName | None = None
    model: str | None = None
    backup_runtime: str | None = None
    backup_model: str | None = None
    effort: str | None = None
    access: AccessName | None = None
    approval_policy: ApprovalPolicy | None = None
    network: NetworkFlag | None = None
    # The bot's half of computer use (plan 0060 D10); the host switch is
    # `[computer_use] enabled` in config.toml.
    computer_use: bool | None = None
    browser_enabled: bool | None = None
    folder_id: str | None = None
    paused: bool | None = None
    can_create_bots: bool | None = None
    notifications: bool | None = None
    reply_aloud: bool | None = None
    op_id: str | None = None


class BotsDeleteParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bot_id: str
    purge: bool = False
    op_id: str | None = None


class BotsDeleteResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str


class AgentsListParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bot_id: str


class AgentsListResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agents: list[AgentRecord]


class AgentSwitchRuntimeParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent_id: str
    runtime: RuntimeName
    op_id: str | None = None


class AgentsGetParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent_id: str


class ModelInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    provider: str
    name: str


class ModelsListParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    include_cli: bool = False


class ModelsListResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    models: list[ModelInfo]


class SkillsListParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bot_id: str


class SkillSummary(BaseModel):
    id: str
    name: str
    description: str
    source: str
    revision: str | None
    enabled: bool
    problem: str | None


class SkillsListResult(BaseModel):
    skills: list[SkillSummary]


class SkillsEnableParams(SkillsListParams):
    name: str
    on: bool
    op_id: str | None = None


class SkillsResult(BaseModel):
    ok: bool


class MessagesSendParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bot_id: str
    text: str
    agent_id: str | None = None
    new_agent: bool = False
    op_id: str | None = None


class MessagesSendResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    job_id: str
    agent_id: str


class MessagesRerouteParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message_id: str
    agent_id: str | None = None
    new: bool = False
    op_id: str | None = None


class MessagesRerouteResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    job_id: str
    agent_id: str


class MessagesListParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bot_id: str
    cursor: str | None = None


class MessagesListResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    messages: list[MessageRecord]
    next_cursor: str | None


class PendingListParams(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PendingListResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pending: list[PendingRecord]


class PendingAnswerParams(BaseModel):
    """An approval takes ``answer``. A question takes ``option_id`` or ``text``."""

    model_config = ConfigDict(extra="forbid")

    pending_id: str
    answer: Literal["approve", "deny"] | None = None
    option_id: str | None = None
    text: str | None = None
    op_id: str | None = None


class PendingAnswerResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    status: str
    job_id: str | None = None


class TurnsSnapshotParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    turn_id: str


class TurnsSnapshotResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str
    status: str


class VoiceTranscribeParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    stream_id: UUID
    bot_id: str
    agent_id: str | None = None
    op_id: str | None = None


class VoiceTranscribeResult(BaseModel):
    text: str
    job_id: str
    agent_id: str


class VoiceSpeakParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message_id: str


class VoiceSpeakResult(BaseModel):
    stream_id: UUID


class VoiceStatusResult(BaseModel):
    enabled: bool
    can_transcribe: bool
    can_speak: bool


class BrowserViewOpenParams(BaseModel):
    """Start the live view of a bot's browser (plan 0060 D5)."""

    model_config = ConfigDict(extra="forbid")

    bot_id: str = Field(min_length=1, max_length=64)


class BrowserAssist(BaseModel):
    """An assist waiting for the user (plan 0060 D6)."""

    assist_id: str
    reason: str


class BrowserViewOpenResult(BaseModel):
    """``view_id`` is null while the bot's browser is not running."""

    view_id: str | None
    assist: BrowserAssist | None = None


class BrowserViewCloseParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    view_id: str = Field(min_length=1, max_length=64)


class BrowserViewCloseResult(BaseModel):
    closed: bool


type BrowserInputType = Literal["move", "click", "scroll", "key", "text"]


class BrowserInputParams(BaseModel):
    """One user input event in frame coordinates (CSS pixels of the page)."""

    model_config = ConfigDict(extra="forbid")

    bot_id: str = Field(min_length=1, max_length=64)
    type: BrowserInputType
    x: float | None = None
    y: float | None = None
    dx: float | None = None
    dy: float | None = None
    key: str | None = Field(default=None, min_length=1, max_length=32)
    text: str | None = Field(default=None, min_length=1, max_length=4096)


class BrowserInputResult(BaseModel):
    ok: bool


class BrowserAssistDoneParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    assist_id: str = Field(min_length=1, max_length=64)
    op_id: str | None = None


class BrowserAssistDoneResult(BaseModel):
    done: bool


type ScreenSourceStatus = Literal["available", "needs_permission", "unavailable"]


class ScreenSourcesParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bot_id: str = Field(min_length=1, max_length=64)


class ScreenSourceInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source: ScreenSourceName
    available: bool
    status: ScreenSourceStatus
    control: bool
    reason: str | None = None


class ScreenSourcesResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sources: list[ScreenSourceInfo]


class ScreenOpenParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bot_id: str = Field(min_length=1, max_length=64)
    source: ScreenSourceName
    mode: ScreenMode = "view"


class ScreenSignal(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["screen"] = "screen"
    session_id: str
    source: ScreenSourceName
    mode: ScreenMode


class ScreenOpenResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    session_id: str
    signal: ScreenSignal


class ScreenControlParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    session_id: str = Field(min_length=1, max_length=64)
    on: bool


class ScreenControlResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ok: bool
    control: bool
    paused: bool


class ScreenCloseParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    session_id: str = Field(min_length=1, max_length=64)


class ScreenCloseResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    closed: bool


class ScreenSnapshotParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bot_id: str = Field(min_length=1, max_length=64)
    source: ScreenSourceName = "host"


class ScreenSnapshotResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mime: str
    data: str
    width: int
    height: int


class ScreenInputParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    session_id: str = Field(min_length=1, max_length=64)
    event: JsonObject


class ScreenInputResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ok: bool


class ScreenStopBotParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bot_id: str = Field(min_length=1, max_length=64)
    session_id: str | None = Field(default=None, min_length=1, max_length=64)
    op_id: str | None = None


class ScreenStopBotResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    turn_id: str | None
    status: str
    cancelled: bool


class TurnsCancelParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    turn_id: str
    op_id: str | None = None


class TurnsCancelResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    turn_id: str
    status: str


class SharesCreateParams(BaseModel):
    """A read-only link. The returned ``path`` holds the only copy of its secret."""

    model_config = ConfigDict(extra="forbid")

    label: str
    bot_id: str | None = None
    expires_in_hours: int = 168
    op_id: str | None = None


class SharesCreateResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    share: ShareRecord
    path: str


class SharesListParams(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SharesListResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    shares: list[ShareRecord]


class SharesRevokeParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    share_id: str
    op_id: str | None = None


class PairingStartParams(BaseModel):
    """Mint a one-time pairing ticket (plan 0055 D1). Owner only."""

    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    scope: Literal["owner", "member", "read_only"] = "member"
    direct_url: str | None = None
    op_id: str | None = None

    @field_validator("direct_url")
    @classmethod
    def _websocket_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        scheme, sep, rest = value.partition("://")
        if sep == "" or scheme not in {"ws", "wss"} or rest.split("/", 1)[0] == "":
            raise ValueError("direct_url must be a ws:// or wss:// URL")
        return value


class PairingStartResult(BaseModel):
    """The ticket, its short code and the QR URI are shown once, to this response."""

    model_config = ConfigDict(extra="forbid")

    ticket: str
    qr_uri: str
    short_code: str
    expires_at: datetime


class FilesUploadParams(BaseModel):
    """Upload one shared file into a bot's workspace (plan 0090 D6)."""

    model_config = ConfigDict(extra="forbid")

    bot_id: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=160)
    mime: str = Field(min_length=1, max_length=120)
    data: str
    op_id: str | None = None


class FilesUploadResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    attachment_id: str
    path: str
    size: int


class FilesUploadBeginParams(BaseModel):
    """Start a chunked shared-file upload (plan 0090 D6)."""

    model_config = ConfigDict(extra="forbid")

    bot_id: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=160)
    mime: str = Field(min_length=1, max_length=120)
    size: int | None = Field(default=None, ge=0)
    op_id: str | None = None


class FilesUploadBeginResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    upload_id: str
    received: int
    chunk_size: int


class FilesUploadAppendParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    upload_id: str = Field(min_length=1, max_length=128)
    data: str
    op_id: str | None = None


class FilesUploadAppendResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    upload_id: str
    received: int


class FilesUploadFinishParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    upload_id: str = Field(min_length=1, max_length=128)
    op_id: str | None = None


class PushRegisterParams(BaseModel):
    """Register this device's push key / APNs token with the host (plan 0080 D7)."""

    model_config = ConfigDict(extra="forbid")

    pubkey_x25519: str | None = None
    token: str | None = None
    platform: str = "web"
    op_id: str | None = None


class PushRegisterResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    device_id: str
    registered: bool = True


class PushRegisterActivityParams(BaseModel):
    """Register this device's Live Activity push token with the host (plan 0090 D5)."""

    model_config = ConfigDict(extra="forbid")

    device_id: str = Field(min_length=1, max_length=64)
    activity_token: str = Field(min_length=1, max_length=512)
    op_id: str | None = None


class PushRegisterActivityResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    device_id: str
    registered: bool = True


class DevicesListParams(BaseModel):
    model_config = ConfigDict(extra="forbid")


class DevicesListResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    devices: list[DeviceRecord]


class DevicesRenameParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    name: str
    op_id: str | None = None


class DevicesRevokeParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    op_id: str | None = None


class DevicesSelfParams(BaseModel):
    model_config = ConfigDict(extra="forbid")


class FleetBriefParams(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RoutinesListParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bot_id: str | None = None
    include_cancelled: bool = False


class RoutinesListResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    routines: list[RoutineRecord]


class RoutinesCreateParams(BaseModel):
    """``schedule`` is five-field cron, read in ``timezone`` (an IANA name)."""

    model_config = ConfigDict(extra="forbid")

    bot_id: str
    name: str
    schedule: str = ""
    timezone: str = "UTC"
    text: str
    trigger_kind: TriggerKind = "cron"
    interval_s: int | None = None
    once_at: datetime | None = None
    missed_policy: MissedPolicy = "run_once"
    continue_agent_id: str | None = None
    silent_allowed: bool = True
    op_id: str | None = None


class RoutinesCreateResult(RoutineRecord):
    """Owner-only create response. The op log removes the one-time signing secret."""

    secret: str | None = None
    # Plan 0080 D10: the local hook URL always, and the public edge URL when configured.
    hook_url: str | None = None
    hook_public_url: str | None = None


class RoutinesUpdateParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    routine_id: str
    name: str | None = None
    schedule: str | None = None
    timezone: str | None = None
    text: str | None = None
    trigger_kind: TriggerKind | None = None
    interval_s: int | None = None
    once_at: datetime | None = None
    missed_policy: MissedPolicy | None = None
    continue_agent_id: str | None = None
    silent_allowed: bool | None = None
    op_id: str | None = None


class RoutineRunResult(BaseModel):
    job_id: str


class RoutineRunRecord(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    routine_id: str
    job_id: str
    agent_id: str
    scheduled_for: datetime
    started_at: datetime | None
    status: str
    silent: bool
    useful: bool
    cost_usd: float | None
    error: JsonObject | None


class RoutineRunsParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    routine_id: str
    limit: int = Field(default=30, ge=1, le=100)


class RoutineRunsResult(BaseModel):
    runs: list[RoutineRunRecord]


type EvalKind = Literal["offline", "online", "decisions"]


class EvalRunRecord(BaseModel):
    """One stored eval run. ``summary`` holds its case counts and mean score."""

    model_config = ConfigDict(from_attributes=True)

    id: str
    kind: EvalKind
    suite: str
    bot_id: str | None
    runtime: str
    model: str
    started_at: datetime
    finished_at: datetime | None
    status: str
    summary: JsonObject

    @field_validator("started_at", "finished_at")
    @classmethod
    def _with_offset(cls, value: datetime | None) -> datetime | None:
        """SQLite drops the offset. Clients would read a value without one as local time."""
        return value.replace(tzinfo=UTC) if value is not None and value.tzinfo is None else value


class EvalScoreRecord(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    run_id: str
    case: str
    turn_id: str | None
    evaluator: str
    score: float | None
    passed: bool | None
    reason: str
    cost_usd: float | None
    trace_id: str | None


class EvalsRunsParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bot_id: str | None = None
    kind: EvalKind | None = None
    limit: int = Field(default=50, ge=1, le=500)
    before: str | None = None
    """A run id: only the runs listed after it, which is the next page."""


class EvalsRunsResult(BaseModel):
    runs: list[EvalRunRecord]


class EvalsScoresParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str


class EvalsScoresResult(BaseModel):
    scores: list[EvalScoreRecord]


class RoutineIdParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    routine_id: str
    op_id: str | None = None


class FleetOverviewParams(BaseModel):
    """``bot_id`` narrows only the finished list."""

    model_config = ConfigDict(extra="forbid")

    bot_id: str | None = None


class MemoriesListParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bot_id: str


class MemoriesListResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    memories: list[MemoryRecord]


class MemoriesUpdateParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    text: str
    revision: int | None = None
    op_id: str | None = None


class MemoriesDeleteParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    op_id: str | None = None


class MemoriesDeleteResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str


class MemoriesPinParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    tier: Literal["pinned", "recall"] | None = None
    revision: int | None = None
    op_id: str | None = None


class AppsReadParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bot_id: str = Field(min_length=1, max_length=160)
    message_id: str = Field(min_length=1, max_length=160)
    attachment_id: str = Field(min_length=1, max_length=160)


class AppsReadResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    html: str


class UiActionParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    surface_id: str = Field(min_length=1, max_length=160)
    action: str = Field(min_length=1, max_length=120, pattern=r"^[A-Za-z0-9._:/-]+$")
    data: JsonObject
    op_id: str | None = None


class UiActionResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    surface_id: str
    job_id: str | None
    seq: int


class SecretSubmitParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_id: str = Field(min_length=1, max_length=160)
    value: SecretStr = Field(min_length=1, max_length=65536)
    op_id: str | None = None


class SecretsListParams(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SecretsListResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    secrets: list[SecretMetadata]


class SecretNameParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(max_length=180, pattern=NAME_PATTERN)
    scope: SecretScope = "host"
    owner_id: str | None = Field(default=None, max_length=160)
    op_id: str | None = None


class SecretRemoveResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    status: Literal["removed"] = "removed"


class RuntimeSigninParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    runtime: str = Field(min_length=1, max_length=80)
    op_id: str | None = None


class RuntimeSigninStatusParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_id: str = Field(min_length=1, max_length=160)


class RuntimeSigninResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_id: str
    runtime: str
    status: Literal["pending", "complete", "failed"]
    url: str | None = None
    code: str | None = None


@dataclass(frozen=True, slots=True)
class MethodSpec:
    name: str
    params: type[BaseModel]
    result: type[BaseModel]
    mutating: bool


def _spec(
    name: str,
    params: type[BaseModel],
    result: type[BaseModel],
    *,
    mutating: bool,
) -> MethodSpec:
    return MethodSpec(name=name, params=params, result=result, mutating=mutating)


METHODS: dict[str, MethodSpec] = {
    spec.name: spec
    for spec in (
        _spec("control.confirm", ControlConfirmParams, ControlConfirmResult, mutating=True),
        _spec("bots.fs_list", FsGrantListParams, FsGrantList, mutating=False),
        _spec("bots.fs_grant", FsGrantParams, FsGrant, mutating=True),
        _spec("bots.fs_revoke", FsRevokeParams, FsRevokeResult, mutating=True),
        _spec("control.get", SystemInfoParams, ProfileResult, mutating=False),
        _spec("control.set", ControlSetParams, ProfileResult, mutating=True),
        _spec("audit.list", AuditListParams, AuditPage, mutating=False),
        _spec("system.info", SystemInfoParams, SystemInfoResult, mutating=False),
        _spec("files.read", WorkspacePath, FilePreview, mutating=False),
        _spec("files.list", WorkspacePath, FilesList, mutating=False),
        _spec("files.upload", FilesUploadParams, FilesUploadResult, mutating=True),
        _spec("files.upload_begin", FilesUploadBeginParams, FilesUploadBeginResult, mutating=True),
        _spec(
            "files.upload_append",
            FilesUploadAppendParams,
            FilesUploadAppendResult,
            mutating=True,
        ),
        _spec("files.upload_finish", FilesUploadFinishParams, FilesUploadResult, mutating=True),
        _spec("history.read", HistoryParams, HistoryResult, mutating=False),
        _spec("system.ping", SystemPingParams, SystemPingResult, mutating=True),
        _spec("link.offer", LinkOfferParams, LinkOfferResult, mutating=False),
        _spec("link.candidate", LinkCandidateParams, LinkOkResult, mutating=False),
        _spec("link.close", LinkCloseParams, LinkOkResult, mutating=False),
        _spec("host.set_sandbox_mode", SandboxModeParams, SandboxModeResult, mutating=True),
        _spec("sync.since", SyncSinceParams, SyncSinceResult, mutating=False),
        _spec("apps.read", AppsReadParams, AppsReadResult, mutating=False),
        _spec("ui.action", UiActionParams, UiActionResult, mutating=True),
        _spec("secret.submit", SecretSubmitParams, Receipt, mutating=True),
        _spec("secrets.list", SecretsListParams, SecretsListResult, mutating=False),
        _spec("secrets.rotate", SecretNameParams, Receipt, mutating=True),
        _spec("secrets.remove", SecretNameParams, SecretRemoveResult, mutating=True),
        _spec("runtime.signin", RuntimeSigninParams, RuntimeSigninResult, mutating=True),
        _spec(
            "runtime.signin.status", RuntimeSigninStatusParams, RuntimeSigninResult, mutating=False
        ),
        _spec("bots.create", BotsCreateParams, BotRecord, mutating=True),
        _spec("bots.list", BotsListParams, BotsListResult, mutating=False),
        _spec("bots.get", BotsGetParams, BotRecord, mutating=False),
        _spec("bots.update", BotsUpdateParams, BotRecord, mutating=True),
        _spec("bots.delete", BotsDeleteParams, BotsDeleteResult, mutating=True),
        _spec("agents.list", AgentsListParams, AgentsListResult, mutating=False),
        _spec("agents.get", AgentsGetParams, AgentRecord, mutating=False),
        _spec("agents.switch_runtime", AgentSwitchRuntimeParams, AgentRecord, mutating=True),
        _spec("models.list", ModelsListParams, ModelsListResult, mutating=False),
        _spec("skills.list", SkillsListParams, SkillsListResult, mutating=False),
        _spec("skills.enable", SkillsEnableParams, SkillsResult, mutating=True),
        _spec("mcp.secret_refs", McpSecretRefsParams, McpSecretRefsResult, mutating=False),
        _spec("mcp.list", McpListParams, McpListResult, mutating=False),
        _spec("mcp.add", McpAddParams, ServerRecord, mutating=True),
        _spec("mcp.update", McpUpdateParams, ServerRecord, mutating=True),
        _spec("mcp.remove", McpMutationParams, McpDone, mutating=True),
        _spec("mcp.allow", McpAllowParams, McpDone, mutating=True),
        _spec("mcp.deny", McpAllowParams, McpDone, mutating=True),
        _spec("mcp.test", McpServerParams, McpTestResult, mutating=False),
        _spec("mcp.oauth_start", OAuthStartParams, OAuthStartResult, mutating=True),
        _spec("mcp.oauth_complete", OAuthCompleteParams, McpDone, mutating=True),
        _spec("messages.send", MessagesSendParams, MessagesSendResult, mutating=True),
        _spec("messages.reroute", MessagesRerouteParams, MessagesRerouteResult, mutating=True),
        _spec("messages.list", MessagesListParams, MessagesListResult, mutating=False),
        _spec("pending.list", PendingListParams, PendingListResult, mutating=False),
        _spec("pending.answer", PendingAnswerParams, PendingAnswerResult, mutating=True),
        _spec("turns.snapshot", TurnsSnapshotParams, TurnsSnapshotResult, mutating=False),
        _spec("turns.cancel", TurnsCancelParams, TurnsCancelResult, mutating=True),
        _spec("memories.list", MemoriesListParams, MemoriesListResult, mutating=False),
        _spec("memories.update", MemoriesUpdateParams, MemoryRecord, mutating=True),
        _spec("memories.delete", MemoriesDeleteParams, MemoriesDeleteResult, mutating=True),
        _spec("memories.pin", MemoriesPinParams, MemoryRecord, mutating=True),
        _spec("fleet.overview", FleetOverviewParams, FleetOverview, mutating=False),
        _spec("fleet.brief", FleetBriefParams, FleetBrief, mutating=False),
        _spec("shares.create", SharesCreateParams, SharesCreateResult, mutating=True),
        _spec("shares.list", SharesListParams, SharesListResult, mutating=False),
        _spec("shares.revoke", SharesRevokeParams, ShareRecord, mutating=True),
        _spec("pairing.start", PairingStartParams, PairingStartResult, mutating=True),
        _spec("devices.list", DevicesListParams, DevicesListResult, mutating=False),
        _spec("devices.rename", DevicesRenameParams, DeviceRecord, mutating=True),
        _spec("devices.revoke", DevicesRevokeParams, DeviceRecord, mutating=True),
        _spec("devices.self", DevicesSelfParams, DeviceRecord, mutating=False),
        _spec("push.register", PushRegisterParams, PushRegisterResult, mutating=True),
        _spec(
            "push.register_activity",
            PushRegisterActivityParams,
            PushRegisterActivityResult,
            mutating=True,
        ),
        _spec("device_grants.list", DeviceGrantsListParams, DeviceGrantsListResult, mutating=False),
        _spec("device_grants.grant", DeviceGrantParams, DeviceGrantRecord, mutating=True),
        _spec("device_grants.revoke", DeviceGrantRevokeParams, DeviceGrantRecord, mutating=True),
        _spec("device.upload", DeviceUploadParams, DeviceUploadResult, mutating=True),
        _spec("evals.runs", EvalsRunsParams, EvalsRunsResult, mutating=False),
        _spec("evals.scores", EvalsScoresParams, EvalsScoresResult, mutating=False),
        _spec("routines.list", RoutinesListParams, RoutinesListResult, mutating=False),
        _spec("routines.create", RoutinesCreateParams, RoutinesCreateResult, mutating=True),
        _spec("routines.update", RoutinesUpdateParams, RoutineRecord, mutating=True),
        _spec("routines.pause", RoutineIdParams, RoutineRecord, mutating=True),
        _spec("routines.resume", RoutineIdParams, RoutineRecord, mutating=True),
        _spec("routines.cancel", RoutineIdParams, RoutineRecord, mutating=True),
        _spec("routines.test", RoutineIdParams, RoutineRunResult, mutating=True),
        _spec("routines.runs", RoutineRunsParams, RoutineRunsResult, mutating=False),
        _spec("voice.transcribe", VoiceTranscribeParams, VoiceTranscribeResult, mutating=True),
        _spec("voice.speak", VoiceSpeakParams, VoiceSpeakResult, mutating=False),
        _spec("voice.status", EmptyParams, VoiceStatusResult, mutating=False),
        _spec("browser.view.open", BrowserViewOpenParams, BrowserViewOpenResult, mutating=False),
        _spec("browser.view.close", BrowserViewCloseParams, BrowserViewCloseResult, mutating=False),
        _spec("browser.input", BrowserInputParams, BrowserInputResult, mutating=False),
        _spec(
            "browser.assist.done",
            BrowserAssistDoneParams,
            BrowserAssistDoneResult,
            mutating=True,
        ),
        _spec("screen.sources", ScreenSourcesParams, ScreenSourcesResult, mutating=False),
        _spec("screen.open", ScreenOpenParams, ScreenOpenResult, mutating=False),
        _spec("screen.control", ScreenControlParams, ScreenControlResult, mutating=False),
        _spec("screen.close", ScreenCloseParams, ScreenCloseResult, mutating=False),
        _spec("screen.snapshot", ScreenSnapshotParams, ScreenSnapshotResult, mutating=False),
        _spec("screen.input", ScreenInputParams, ScreenInputResult, mutating=False),
        _spec("screen.stop_bot", ScreenStopBotParams, ScreenStopBotResult, mutating=False),
    )
}
