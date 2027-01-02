"""SQLAlchemy models for the host store (D2, D10, D11)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    TypeDecorator,
    UniqueConstraint,
    false,
    text,
)
from sqlalchemy.engine.interfaces import Dialect
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship
from sqlalchemy.sql.sqltypes import NullType

from sevn.contracts.errors import JsonValue


class Base(DeclarativeBase):
    pass


class _IsoDateTime(TypeDecorator[datetime]):
    """DateTime column whose SQLite text keeps the UTC offset."""

    impl = DateTime(timezone=True)
    cache_ok = True

    def bind_processor(self, dialect: Dialect) -> Any:
        _ = dialect

        def process(value: datetime | None) -> Any:
            if value is None:
                return None
            if value.tzinfo is None:
                value = value.replace(tzinfo=UTC)
            return value.isoformat()

        return process

    def result_processor(self, dialect: Dialect, coltype: Any) -> Any:
        _ = (dialect, coltype)

        def process(value: Any) -> datetime | None:
            if value is None:
                return None
            if isinstance(value, datetime):
                if value.tzinfo is None:
                    return value.replace(tzinfo=UTC)
                return value
            parsed = datetime.fromisoformat(str(value))
            if parsed.tzinfo is None:
                return parsed.replace(tzinfo=UTC)
            return parsed

        return process


class Event(Base):
    __tablename__ = "events"
    __table_args__ = ({"sqlite_autoincrement": True},)

    seq: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    type: Mapped[str] = mapped_column(String, nullable=False)
    entity: Mapped[str] = mapped_column(String, nullable=False)
    payload: Mapped[dict[str, object]] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class OpLogEntry(Base):
    __tablename__ = "op_log"

    op_id: Mapped[str] = mapped_column(String, primary_key=True)
    method: Mapped[str] = mapped_column(String, nullable=False)
    result: Mapped[dict[str, object]] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class Bot(Base):
    __tablename__ = "bots"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    name: Mapped[str] = mapped_column(String, nullable=False)
    title: Mapped[str] = mapped_column(String, nullable=False)
    scope: Mapped[str] = mapped_column(String, nullable=False)
    instructions: Mapped[str] = mapped_column(String, nullable=False)
    avatar: Mapped[str] = mapped_column(String, nullable=False)
    runtime: Mapped[str] = mapped_column(String, nullable=False)
    backup_runtime: Mapped[str | None] = mapped_column(String)
    backup_model: Mapped[str | None] = mapped_column(String)
    model: Mapped[str] = mapped_column(String, nullable=False)
    effort: Mapped[str | None] = mapped_column(String, nullable=True)
    access: Mapped[str] = mapped_column(String, nullable=False)
    approval_policy: Mapped[str] = mapped_column(String, nullable=False)
    workspace_path: Mapped[str] = mapped_column(String, nullable=False)
    folder_id: Mapped[str | None] = mapped_column(String, nullable=True)
    paused: Mapped[bool] = mapped_column(Boolean, nullable=False)
    can_create_bots: Mapped[bool] = mapped_column(Boolean, nullable=False)
    reply_aloud: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="0"
    )
    notifications: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="0"
    )
    browser_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="1"
    )
    computer_use: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="0"
    )
    created_by: Mapped[str] = mapped_column(String, nullable=False)
    created_by_agent_id: Mapped[str | None] = mapped_column(String)
    created_from_message_id: Mapped[str | None] = mapped_column(String)
    creation_depth: Mapped[int] = mapped_column(default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    network: Mapped[str] = mapped_column(
        String,
        nullable=False,
        default="off",
        server_default="off",
    )


class Agent(Base):
    __tablename__ = "agents"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    bot_id: Mapped[str] = mapped_column(
        String,
        ForeignKey("bots.id", ondelete="CASCADE"),
        nullable=False,
    )
    # threads.agent_id is the foreign key. This column is plain text so the pair
    # can be inserted together; deleting the agent still cascades the thread.
    thread_id: Mapped[str] = mapped_column(String, nullable=False)
    title: Mapped[str] = mapped_column(String, nullable=False)
    summary: Mapped[str] = mapped_column(String, nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False)
    runtime: Mapped[str] = mapped_column(String, nullable=False)
    runtime_transfer_pending: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=false()
    )
    runtime_session_ref: Mapped[str | None] = mapped_column(String, nullable=True)
    origin_job_id: Mapped[str | None] = mapped_column(String, nullable=True)
    isolation: Mapped[str] = mapped_column(String, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_activity_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    idle_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Thread(Base):
    __tablename__ = "threads"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    bot_id: Mapped[str] = mapped_column(
        String,
        ForeignKey("bots.id", ondelete="CASCADE"),
        nullable=False,
    )
    agent_id: Mapped[str] = mapped_column(
        String,
        ForeignKey("agents.id", ondelete="CASCADE"),
        nullable=False,
    )
    kind: Mapped[str] = mapped_column(String, nullable=False)
    summary: Mapped[str] = mapped_column(String, nullable=False)
    summary_upto: Mapped[str | None] = mapped_column(String, nullable=True)


class Turn(Base):
    __tablename__ = "turns"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    agent_id: Mapped[str] = mapped_column(
        String,
        ForeignKey("agents.id", ondelete="CASCADE"),
        nullable=False,
    )
    thread_id: Mapped[str] = mapped_column(
        String,
        ForeignKey("threads.id", ondelete="CASCADE"),
        nullable=False,
    )
    job_ids: Mapped[list[str]] = mapped_column(JSON, nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False)
    runtime: Mapped[str | None] = mapped_column(String)
    failover_from: Mapped[str | None] = mapped_column(String)
    failover_reason: Mapped[str | None] = mapped_column(String)
    model: Mapped[str] = mapped_column(String, nullable=False)
    usage: Mapped[dict[str, object]] = mapped_column(JSON, nullable=False)
    # none_as_null: a turn without an archive stores SQL NULL, not JSON "null".
    model_messages: Mapped[list[object] | None] = mapped_column(
        JSON(none_as_null=True), nullable=True
    )
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Message(Base):
    __tablename__ = "messages"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    thread_id: Mapped[str] = mapped_column(
        String,
        ForeignKey("threads.id", ondelete="CASCADE"),
        nullable=False,
    )
    turn_id: Mapped[str] = mapped_column(
        String,
        ForeignKey("turns.id", ondelete="CASCADE"),
        nullable=False,
    )
    agent_id: Mapped[str] = mapped_column(
        String,
        ForeignKey("agents.id", ondelete="CASCADE"),
        nullable=False,
    )
    role: Mapped[str] = mapped_column(String, nullable=False)
    author: Mapped[str] = mapped_column(String, nullable=False)
    parts: Mapped[list[object]] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    hidden: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="0")
    # Orders a flush so a new turn row exists before its messages.
    turn: Mapped[Turn] = relationship(foreign_keys=[turn_id])


class UiSurface(Base):
    __tablename__ = "ui_surfaces"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    agent_id: Mapped[str] = mapped_column(
        String, ForeignKey("agents.id", ondelete="CASCADE"), nullable=False
    )
    message_id: Mapped[str] = mapped_column(
        String, ForeignKey("messages.id", ondelete="CASCADE"), nullable=False
    )
    state: Mapped[list[dict[str, JsonValue]]] = mapped_column(JSON, nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)


class SecretRef(Base):
    __tablename__ = "secret_refs"
    __table_args__ = (
        UniqueConstraint("scope", "owner_id", "name", name="uq_secret_ref_owner_name"),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True)
    name: Mapped[str] = mapped_column(String, nullable=False)
    scope: Mapped[str] = mapped_column(String, nullable=False)
    owner_id: Mapped[str] = mapped_column(String, nullable=False)
    kind: Mapped[str] = mapped_column(String, nullable=False)
    store_key: Mapped[str] = mapped_column(String, nullable=False, unique=True)
    created_by: Mapped[str | None] = mapped_column(String, nullable=True)
    used_by: Mapped[list[str]] = mapped_column(JSON, nullable=False)
    last_used_at: Mapped[datetime | None] = mapped_column(_IsoDateTime, nullable=True)


class SecretRequest(Base):
    __tablename__ = "secret_requests"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    name: Mapped[str] = mapped_column(String, nullable=False)
    label: Mapped[str] = mapped_column(String, nullable=False)
    help: Mapped[str | None] = mapped_column(String, nullable=True)
    help_url: Mapped[str | None] = mapped_column(String, nullable=True)
    kind: Mapped[str] = mapped_column(String, nullable=False)
    scope: Mapped[str] = mapped_column(String, nullable=False)
    owner_id: Mapped[str] = mapped_column(String, nullable=False)
    agent_id: Mapped[str | None] = mapped_column(
        String, ForeignKey("agents.id", ondelete="CASCADE")
    )
    turn_id: Mapped[str | None] = mapped_column(String, ForeignKey("turns.id", ondelete="CASCADE"))
    status: Mapped[str] = mapped_column(String, nullable=False)
    submit_op_id: Mapped[str | None] = mapped_column(String, nullable=True, unique=True)
    created_at: Mapped[datetime] = mapped_column(_IsoDateTime, nullable=False)


class McpAppAttachment(Base):
    __tablename__ = "mcp_app_attachments"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    bot_id: Mapped[str] = mapped_column(
        String, ForeignKey("bots.id", ondelete="CASCADE"), nullable=False
    )
    agent_id: Mapped[str] = mapped_column(
        String, ForeignKey("agents.id", ondelete="CASCADE"), nullable=False
    )
    resource_uri: Mapped[str] = mapped_column(String, nullable=False)
    html: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(_IsoDateTime, nullable=False)


class Job(Base):
    __tablename__ = "jobs"
    __table_args__ = (Index("ix_jobs_peer_root", "root_job_id", "reply_to_agent_id"),)

    id: Mapped[str] = mapped_column(String, primary_key=True)
    to_bot_id: Mapped[str] = mapped_column(
        String,
        ForeignKey("bots.id", ondelete="CASCADE"),
        nullable=False,
    )
    agent_id: Mapped[str | None] = mapped_column(
        String,
        ForeignKey("agents.id", ondelete="CASCADE"),
        nullable=True,
    )
    route_decision_id: Mapped[str | None] = mapped_column(String, nullable=True)
    origin: Mapped[str] = mapped_column(String, nullable=False)
    text: Mapped[str] = mapped_column(String, nullable=False)
    attachments: Mapped[list[object]] = mapped_column(JSON, nullable=False)
    root_job_id: Mapped[str | None] = mapped_column(String)
    reply_to_agent_id: Mapped[str | None] = mapped_column(String)
    reply_to: Mapped[str | None] = mapped_column(String, nullable=True)
    expects_reply: Mapped[bool] = mapped_column(Boolean, nullable=False)
    hop: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(_IsoDateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(_IsoDateTime, nullable=True)
    # Set on a run of a routine. ``silent`` is set when the run said it had
    # nothing to report (``routine.silent``).
    routine_id: Mapped[str | None] = mapped_column(String, nullable=True)
    silent: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="0")
    # W3C ``traceparent`` of the job's root span; NULL while tracing is off (plan 0015 D5).
    trace_parent: Mapped[str | None] = mapped_column(Text, nullable=True)


class Routine(Base):
    """A prompt a bot runs on a cron schedule (plan fleet-dashboards, phase 4)."""

    __tablename__ = "routines"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    bot_id: Mapped[str] = mapped_column(
        String,
        ForeignKey("bots.id", ondelete="CASCADE"),
        nullable=False,
    )
    name: Mapped[str] = mapped_column(String, nullable=False)
    schedule: Mapped[str] = mapped_column(String, nullable=False)
    timezone: Mapped[str] = mapped_column(String, nullable=False)
    text: Mapped[str] = mapped_column(String, nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False)
    paused_reason: Mapped[str | None] = mapped_column(String, nullable=True)
    next_run: Mapped[datetime | None] = mapped_column(_IsoDateTime, nullable=True)
    last_run: Mapped[datetime | None] = mapped_column(_IsoDateTime, nullable=True)
    # When the owner resumed a routine the budget had paused. The budget sweep
    # leaves it running for the rest of that day.
    budget_resumed_at: Mapped[datetime | None] = mapped_column(_IsoDateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(_IsoDateTime, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(_IsoDateTime, nullable=False)

    trigger_kind: Mapped[str] = mapped_column(
        String, nullable=False, default="cron", server_default="cron"
    )
    interval_s: Mapped[int | None] = mapped_column(Integer)
    once_at: Mapped[datetime | None] = mapped_column(_IsoDateTime)
    missed_policy: Mapped[str] = mapped_column(
        String, nullable=False, default="run_once", server_default="run_once"
    )
    continue_agent_id: Mapped[str | None] = mapped_column(String)
    silent_allowed: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="1"
    )
    last_run_at: Mapped[datetime | None] = mapped_column(_IsoDateTime)
    last_useful_at: Mapped[datetime | None] = mapped_column(_IsoDateTime)
    route_id: Mapped[str | None] = mapped_column(String, index=True, unique=True)


class RoutineRun(Base):
    """The persisted execution of one routine trigger or manual request."""

    __tablename__ = "routine_runs"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    routine_id: Mapped[str] = mapped_column(
        String, ForeignKey("routines.id", ondelete="CASCADE"), index=True
    )
    job_id: Mapped[str] = mapped_column(
        String, ForeignKey("jobs.id", ondelete="CASCADE"), unique=True
    )
    agent_id: Mapped[str] = mapped_column(String)
    scheduled_for: Mapped[datetime] = mapped_column(_IsoDateTime)
    started_at: Mapped[datetime | None] = mapped_column(_IsoDateTime)
    status: Mapped[str] = mapped_column(String)
    silent: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="0")
    useful: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="0")
    cost_usd: Mapped[float | None] = mapped_column(Float)
    error: Mapped[dict[str, object] | None] = mapped_column(JSON)


class Budget(Base):
    __tablename__ = "budgets"
    __table_args__ = (
        CheckConstraint(
            "(scope = 'host' AND bot_id IS NULL) OR (scope = 'bot' AND bot_id IS NOT NULL)",
            name="ck_budgets_scope_bot",
        ),
        CheckConstraint("period IN ('day', 'month')", name="ck_budgets_period"),
        Index(
            "uq_budgets_bot_period",
            "bot_id",
            "period",
            unique=True,
            sqlite_where=text("bot_id IS NOT NULL"),
        ),
        Index("uq_budgets_host_period", "period", unique=True, sqlite_where=text("bot_id IS NULL")),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True)
    scope: Mapped[str] = mapped_column(String)
    bot_id: Mapped[str | None] = mapped_column(String, ForeignKey("bots.id", ondelete="CASCADE"))
    period: Mapped[str] = mapped_column(String)
    limit_usd: Mapped[float] = mapped_column(Float)
    warn_at: Mapped[float] = mapped_column(Float, nullable=False, default=0.8, server_default="0.8")
    created_at: Mapped[datetime] = mapped_column(_IsoDateTime)


class WebhookReceipt(Base):
    __tablename__ = "webhook_receipts"

    route_id: Mapped[str] = mapped_column(String, primary_key=True)
    delivery_id: Mapped[str] = mapped_column(String, primary_key=True)
    received_at: Mapped[datetime] = mapped_column(_IsoDateTime)


class MetricPoint(Base):
    """One value a bot reported for a metric (plan fleet-dashboards, phase 6)."""

    __tablename__ = "metric_points"
    __table_args__ = (Index("ix_metric_points_key_bot_as_of", "key", "bot_id", "as_of"),)

    id: Mapped[str] = mapped_column(String, primary_key=True)
    bot_id: Mapped[str] = mapped_column(
        String,
        ForeignKey("bots.id", ondelete="CASCADE"),
        nullable=False,
    )
    key: Mapped[str] = mapped_column(String, nullable=False)
    label: Mapped[str] = mapped_column(String, nullable=False)
    value: Mapped[float | None] = mapped_column(Float, nullable=True)
    unit: Mapped[str] = mapped_column(String, nullable=False)
    source: Mapped[str] = mapped_column(String, nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False)
    as_of: Mapped[datetime] = mapped_column(_IsoDateTime, nullable=False)
    freshness_minutes: Mapped[int] = mapped_column(Integer, nullable=False)
    shareable: Mapped[bool] = mapped_column(Boolean, nullable=False)
    created_at: Mapped[datetime] = mapped_column(_IsoDateTime, nullable=False)


class ShareLink(Base):
    """A read-only dashboard link. Only a hash of its secret is stored."""

    __tablename__ = "share_links"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    secret_hash: Mapped[str] = mapped_column(String, nullable=False)
    label: Mapped[str] = mapped_column(String, nullable=False)
    bot_id: Mapped[str | None] = mapped_column(
        String,
        ForeignKey("bots.id", ondelete="CASCADE"),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(_IsoDateTime, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(_IsoDateTime, nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(_IsoDateTime, nullable=True)
    last_opened_at: Mapped[datetime | None] = mapped_column(_IsoDateTime, nullable=True)
    opens: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")


class PendingRequest(Base):
    __tablename__ = "pending_requests"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    turn_id: Mapped[str] = mapped_column(
        String,
        ForeignKey("turns.id", ondelete="CASCADE"),
        nullable=False,
    )
    agent_id: Mapped[str] = mapped_column(
        String,
        ForeignKey("agents.id", ondelete="CASCADE"),
        nullable=False,
    )
    kind: Mapped[str] = mapped_column(String, nullable=False)
    tool_call_id: Mapped[str | None] = mapped_column(String, nullable=True)
    payload: Mapped[dict[str, object]] = mapped_column(JSON, nullable=False)
    answer: Mapped[dict[str, object] | None] = mapped_column(
        JSON(none_as_null=True),
        nullable=True,
    )
    status: Mapped[str] = mapped_column(String, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class DecisionLog(Base):
    """One step of a decision, with the redacted state that was scored (D6)."""

    __tablename__ = "decision_log"
    __table_args__ = (Index("ix_decision_log_created_at", "created_at"),)

    id: Mapped[str] = mapped_column(String, primary_key=True)
    point: Mapped[str] = mapped_column(String, nullable=False)
    input_hash: Mapped[str] = mapped_column(String, nullable=False)
    state_redacted: Mapped[str] = mapped_column(String, nullable=False)
    answers: Mapped[dict[str, object]] = mapped_column(JSON, nullable=False)
    confidences: Mapped[dict[str, object]] = mapped_column(JSON, nullable=False)
    path: Mapped[str] = mapped_column(String, nullable=False)
    outcome: Mapped[str] = mapped_column(String, nullable=False)
    corrected_to: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # The bot whose message was routed, and what the step's model call used
    # (the shared usage shape). Null usage: no model call for this step.
    bot_id: Mapped[str | None] = mapped_column(String, nullable=True)
    # none_as_null: a step with no model call stores SQL NULL, not JSON "null".
    usage: Mapped[dict[str, object] | None] = mapped_column(JSON(none_as_null=True), nullable=True)


class RouteDecisionRow(Base):
    """Links a stored message to the decision log (D6)."""

    __tablename__ = "route_decisions"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    message_id: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class Memory(Base):
    """One bot memory. Later waves of this plan fill the table (D9)."""

    __tablename__ = "memories"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    bot_id: Mapped[str] = mapped_column(
        String,
        ForeignKey("bots.id", ondelete="CASCADE"),
        nullable=False,
    )
    text: Mapped[str] = mapped_column(String, nullable=False)
    tier: Mapped[str] = mapped_column(String, nullable=False)
    origin: Mapped[str] = mapped_column(String, nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class MemoryFts(Base):
    """Columns of the FTS5 ``memories_fts`` virtual table. The migration creates it."""

    __tablename__ = "memories_fts"

    id: Mapped[str | None] = mapped_column(String, primary_key=True, nullable=True)
    text: Mapped[str | None] = mapped_column(String, nullable=True)


class MemoryFtsConfig(Base):
    """FTS5 shadow table created with ``memories_fts``."""

    __tablename__ = "memories_fts_config"
    __table_args__ = ({"sqlite_with_rowid": False},)

    k: Mapped[str] = mapped_column(NullType, primary_key=True)
    v: Mapped[str | None] = mapped_column(NullType, nullable=True)


class MemoryFtsContent(Base):
    """FTS5 shadow table created with ``memories_fts``."""

    __tablename__ = "memories_fts_content"

    id: Mapped[int | None] = mapped_column(Integer, primary_key=True, nullable=True)
    c0: Mapped[str | None] = mapped_column(NullType, nullable=True)
    c1: Mapped[str | None] = mapped_column(NullType, nullable=True)


class MemoryFtsData(Base):
    """FTS5 shadow table created with ``memories_fts``."""

    __tablename__ = "memories_fts_data"

    id: Mapped[int | None] = mapped_column(Integer, primary_key=True, nullable=True)
    block: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)


class MemoryFtsDocsize(Base):
    """FTS5 shadow table created with ``memories_fts``."""

    __tablename__ = "memories_fts_docsize"

    id: Mapped[int | None] = mapped_column(Integer, primary_key=True, nullable=True)
    sz: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)


class MemoryFtsIdx(Base):
    """FTS5 shadow table created with ``memories_fts``."""

    __tablename__ = "memories_fts_idx"
    __table_args__ = ({"sqlite_with_rowid": False},)

    segid: Mapped[str] = mapped_column(NullType, primary_key=True)
    term: Mapped[str] = mapped_column(NullType, primary_key=True)
    pgno: Mapped[str | None] = mapped_column(NullType, nullable=True)


class MessageFts(Base):
    """Columns of the FTS5 ``messages_fts`` virtual table. The migration creates it."""

    __tablename__ = "messages_fts"

    id: Mapped[str | None] = mapped_column(String, primary_key=True, nullable=True)
    text: Mapped[str | None] = mapped_column(String, nullable=True)


class MessageFtsConfig(Base):
    """FTS5 shadow table created with ``messages_fts``."""

    __tablename__ = "messages_fts_config"
    __table_args__ = ({"sqlite_with_rowid": False},)

    k: Mapped[str] = mapped_column(NullType, primary_key=True)
    v: Mapped[str | None] = mapped_column(NullType, nullable=True)


class MessageFtsContent(Base):
    """FTS5 shadow table created with ``messages_fts``."""

    __tablename__ = "messages_fts_content"

    id: Mapped[int | None] = mapped_column(Integer, primary_key=True, nullable=True)
    c0: Mapped[str | None] = mapped_column(NullType, nullable=True)
    c1: Mapped[str | None] = mapped_column(NullType, nullable=True)


class MessageFtsData(Base):
    """FTS5 shadow table created with ``messages_fts``."""

    __tablename__ = "messages_fts_data"

    id: Mapped[int | None] = mapped_column(Integer, primary_key=True, nullable=True)
    block: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)


class MessageFtsDocsize(Base):
    """FTS5 shadow table created with ``messages_fts``."""

    __tablename__ = "messages_fts_docsize"

    id: Mapped[int | None] = mapped_column(Integer, primary_key=True, nullable=True)
    sz: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)


class MessageFtsIdx(Base):
    """FTS5 shadow table created with ``messages_fts``."""

    __tablename__ = "messages_fts_idx"
    __table_args__ = ({"sqlite_with_rowid": False},)

    segid: Mapped[str] = mapped_column(NullType, primary_key=True)
    term: Mapped[str] = mapped_column(NullType, primary_key=True)
    pgno: Mapped[str | None] = mapped_column(NullType, nullable=True)


class AgentLock(Base):
    """Advisory lock on a shared workspace path (D20)."""

    __tablename__ = "agent_locks"

    path: Mapped[str] = mapped_column(String, primary_key=True)
    agent_id: Mapped[str] = mapped_column(
        String,
        ForeignKey("agents.id", ondelete="CASCADE"),
        nullable=False,
    )
    acquired_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class Device(Base):
    """A paired device (plan 0055 D2). Its scope is chosen by the owner at pairing."""

    __tablename__ = "devices"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    name: Mapped[str] = mapped_column(String, nullable=False)
    platform: Mapped[str] = mapped_column(String, nullable=False)
    pubkey_ed25519: Mapped[str] = mapped_column(String, nullable=False)
    pubkey_x25519: Mapped[str | None] = mapped_column(String, nullable=True)
    scope: Mapped[str] = mapped_column(String, nullable=False)
    created_at: Mapped[datetime] = mapped_column(_IsoDateTime, nullable=False)
    last_seen: Mapped[datetime | None] = mapped_column(_IsoDateTime, nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(_IsoDateTime, nullable=True)
    # Plan 0085 D2: the capabilities the device last advertised. NULL reads as none.
    caps: Mapped[list[str] | None] = mapped_column(JSON(none_as_null=True), nullable=True)


class PushRegistration(Base):
    """A device's push registration with the host (plan 0080 D7, W2.1).

    Holds the device's independent X25519 push key and optional APNs token (never logged).
    One live registration per device; the row is updated in place on re-registration.
    """

    __tablename__ = "push_registrations"
    __table_args__ = (Index("ix_push_registrations_device_id", "device_id", unique=True),)

    id: Mapped[str] = mapped_column(String, primary_key=True)
    device_id: Mapped[str] = mapped_column(
        ForeignKey("devices.id", ondelete="CASCADE"), nullable=False
    )
    pubkey_x25519: Mapped[str | None] = mapped_column(String, nullable=True)
    token: Mapped[str | None] = mapped_column(String, nullable=True)
    # Plan 0090 D5: the Live Activity push token, registered separately from the alert token.
    activity_token: Mapped[str | None] = mapped_column(String, nullable=True)
    platform: Mapped[str] = mapped_column(String, nullable=False, default="web")
    created_at: Mapped[datetime] = mapped_column(_IsoDateTime, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(_IsoDateTime, nullable=False)


class DeviceGrant(Base):
    """An owner grant letting one bot use one device capability (plan 0085 D3).

    Revoking sets ``revoked_at``; rows are never deleted. At most one live grant
    exists per ``(device_id, bot_id, cap)``.
    """

    __tablename__ = "device_grants"
    __table_args__ = (
        Index("ix_device_grants_bot_id", "bot_id"),
        Index(
            "uq_device_grants_live",
            "device_id",
            "bot_id",
            "cap",
            unique=True,
            sqlite_where=text("revoked_at IS NULL"),
        ),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True)
    device_id: Mapped[str] = mapped_column(
        ForeignKey("devices.id", ondelete="CASCADE"), nullable=False
    )
    bot_id: Mapped[str] = mapped_column(ForeignKey("bots.id", ondelete="CASCADE"), nullable=False)
    cap: Mapped[str] = mapped_column(String, nullable=False)
    options: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    granted_at: Mapped[datetime] = mapped_column(_IsoDateTime, nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(_IsoDateTime, nullable=True)


class DeviceUpload(Base):
    """One file a device uploaded for a call (plan 0085 D4, D10); bytes in the workspace."""

    __tablename__ = "device_uploads"
    __table_args__ = (Index("ix_device_uploads_call_id", "call_id"),)

    id: Mapped[str] = mapped_column(String, primary_key=True)
    call_id: Mapped[str] = mapped_column(String, nullable=False)
    device_id: Mapped[str] = mapped_column(String, nullable=False)
    bot_id: Mapped[str] = mapped_column(ForeignKey("bots.id", ondelete="CASCADE"), nullable=False)
    turn_id: Mapped[str] = mapped_column(String, nullable=False)
    name: Mapped[str] = mapped_column(String, nullable=False)
    mime: Mapped[str] = mapped_column(String, nullable=False)
    size: Mapped[int] = mapped_column(Integer, nullable=False)
    path: Mapped[str] = mapped_column(String, nullable=False)
    created_at: Mapped[datetime] = mapped_column(_IsoDateTime, nullable=False)


class PairingTicket(Base):
    """A one-time pairing ticket (plan 0055 D1). Only SHA-256 digests are stored."""

    __tablename__ = "pairing_tickets"
    __table_args__ = (
        Index("ix_pairing_tickets_ticket_hash", "ticket_hash", unique=True),
        Index("ix_pairing_tickets_code_hash", "code_hash"),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True)
    host_id: Mapped[str] = mapped_column(String, nullable=False)
    ticket_hash: Mapped[str] = mapped_column(String, nullable=False)
    code_hash: Mapped[str] = mapped_column(String, nullable=False)
    scope: Mapped[str] = mapped_column(String, nullable=False)
    name: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(_IsoDateTime, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(_IsoDateTime, nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(_IsoDateTime, nullable=True)
    failures: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")


class PairingAttempt(Base):
    """One ``pair.complete`` attempt, for the per-host hourly failure limit."""

    __tablename__ = "pairing_attempts"
    __table_args__ = (Index("ix_pairing_attempts_created_at", "created_at"),)

    id: Mapped[str] = mapped_column(String, primary_key=True)
    ok: Mapped[bool] = mapped_column(Boolean, nullable=False)
    created_at: Mapped[datetime] = mapped_column(_IsoDateTime, nullable=False)


class AuditRow(Base):
    __tablename__ = "audit_log"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    actor: Mapped[str] = mapped_column(String)
    session_id: Mapped[str | None] = mapped_column(String, nullable=True)
    device_id: Mapped[str | None] = mapped_column(String, nullable=True)
    bot_id: Mapped[str | None] = mapped_column(String, nullable=True)
    action: Mapped[str] = mapped_column(String)
    detail: Mapped[dict[str, object]] = mapped_column(JSON)
    outcome: Mapped[str] = mapped_column(String)


class BotFsGrant(Base):
    __tablename__ = "bot_fs_grants"
    bot_id: Mapped[str] = mapped_column(ForeignKey("bots.id", ondelete="CASCADE"), primary_key=True)
    path: Mapped[str] = mapped_column(String, primary_key=True)
    mode: Mapped[str] = mapped_column(String)
    device: Mapped[str] = mapped_column(String)
    inode: Mapped[str] = mapped_column(String)


class McpServer(Base):
    __tablename__ = "mcp_servers"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    name: Mapped[str] = mapped_column(String, nullable=False, unique=True)
    transport: Mapped[str] = mapped_column(String, nullable=False)
    command: Mapped[str | None] = mapped_column(String)
    args: Mapped[list[str]] = mapped_column(JSON, nullable=False)
    url: Mapped[str | None] = mapped_column(String)
    env_refs: Mapped[dict[str, str]] = mapped_column(JSON, nullable=False)
    header_refs: Mapped[dict[str, str]] = mapped_column(JSON, nullable=False)
    auth: Mapped[str] = mapped_column(String, nullable=False, server_default="none")
    oauth_refs: Mapped[dict[str, object] | None] = mapped_column(JSON)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class BotMcpServer(Base):
    __tablename__ = "bot_mcp_servers"

    bot_id: Mapped[str] = mapped_column(ForeignKey("bots.id", ondelete="CASCADE"), primary_key=True)
    server_id: Mapped[str] = mapped_column(
        ForeignKey("mcp_servers.id", ondelete="CASCADE"), primary_key=True
    )
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False)


class Skill(Base):
    __tablename__ = "skills"

    name: Mapped[str] = mapped_column(String, primary_key=True)
    current_revision: Mapped[str] = mapped_column(String, nullable=False)


class SkillRevision(Base):
    __tablename__ = "skill_revisions"

    name: Mapped[str] = mapped_column(
        ForeignKey("skills.name", ondelete="CASCADE"), primary_key=True
    )
    revision: Mapped[str] = mapped_column(String, primary_key=True)
    sha256: Mapped[str] = mapped_column(String, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class BotSkill(Base):
    __tablename__ = "bot_skills"

    bot_id: Mapped[str] = mapped_column(ForeignKey("bots.id", ondelete="CASCADE"), primary_key=True)
    name: Mapped[str] = mapped_column(String, primary_key=True)
    pinned_revision: Mapped[str | None] = mapped_column(String)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False)


class EvalRun(Base):
    """One eval run: an offline suite, an online scoring, or the decision suite (plan 0095)."""

    __tablename__ = "eval_runs"
    __table_args__ = (
        CheckConstraint("kind IN ('offline', 'online', 'decisions')", name="ck_eval_runs_kind"),
        Index("ix_eval_runs_started_at", "started_at"),
        Index("ix_eval_runs_bot_id", "bot_id"),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True)
    kind: Mapped[str] = mapped_column(String, nullable=False)
    suite: Mapped[str] = mapped_column(String, nullable=False)
    bot_id: Mapped[str | None] = mapped_column(String)
    runtime: Mapped[str] = mapped_column(String, nullable=False)
    model: Mapped[str] = mapped_column(String, nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String, nullable=False)
    summary: Mapped[dict[str, object]] = mapped_column(JSON, nullable=False)


class EvalScore(Base):
    """One evaluator result for one case (or one scored turn) of an eval run."""

    __tablename__ = "eval_scores"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    run_id: Mapped[str] = mapped_column(
        String, ForeignKey("eval_runs.id", ondelete="CASCADE"), nullable=False, index=True
    )
    case: Mapped[str] = mapped_column(String, nullable=False)
    turn_id: Mapped[str | None] = mapped_column(String)
    evaluator: Mapped[str] = mapped_column(String, nullable=False)
    score: Mapped[float | None] = mapped_column(Float)
    passed: Mapped[bool | None] = mapped_column(Boolean)
    reason: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    cost_usd: Mapped[float | None] = mapped_column(Float)
    trace_id: Mapped[str | None] = mapped_column(String)


class BrowserProfile(Base):
    """A bot's dedicated Chrome profile (plan 0060 D2)."""

    __tablename__ = "browser_profiles"

    bot_id: Mapped[str] = mapped_column(ForeignKey("bots.id", ondelete="CASCADE"), primary_key=True)
    path: Mapped[str] = mapped_column(String, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_used_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ComputerAction(Base):
    """One computer-use action and how it ended (plan 0060 D11). Arguments are redacted."""

    __tablename__ = "computer_actions"
    __table_args__ = (Index("ix_computer_actions_bot_id_at", "bot_id", "at"),)

    id: Mapped[str] = mapped_column(String, primary_key=True)
    bot_id: Mapped[str] = mapped_column(ForeignKey("bots.id", ondelete="CASCADE"), nullable=False)
    agent_id: Mapped[str] = mapped_column(String, nullable=False)
    tool: Mapped[str] = mapped_column(String, nullable=False)
    target_app: Mapped[str] = mapped_column(String, nullable=False)
    target_window: Mapped[str] = mapped_column(String, nullable=False)
    args_redacted: Mapped[str] = mapped_column(String, nullable=False)
    result_status: Mapped[str] = mapped_column(String, nullable=False)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ScreenSession(Base):
    """One screen viewing or control session (plan 0075 D6)."""

    __tablename__ = "screen_sessions"
    __table_args__ = (Index("ix_screen_sessions_bot_id_started_at", "bot_id", "started_at"),)

    id: Mapped[str] = mapped_column(String, primary_key=True)
    bot_id: Mapped[str] = mapped_column(ForeignKey("bots.id", ondelete="CASCADE"), nullable=False)
    device_id: Mapped[str | None] = mapped_column(String)
    source: Mapped[str] = mapped_column(String, nullable=False)
    mode: Mapped[str] = mapped_column(String, nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
