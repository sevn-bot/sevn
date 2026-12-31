"""The runtime seam every backend implements (D3, spec A.2.1)."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, Protocol

from sevn.domain.agents import AgentRecord
from sevn.domain.bots import BotRecord
from sevn.runtime.events import RuntimeEvent

if TYPE_CHECKING:
    from sevn.memory.recall import RecallReport

requested_model: ContextVar[str | None] = ContextVar("requested_runtime_model", default=None)


@dataclass(frozen=True, slots=True)
class SessionRef:
    """Handle returned by ``Runtime.open``."""

    agent_id: str
    session_ref: str | None = None


@dataclass(frozen=True, slots=True)
class PendingAnswer:
    """A user's answer to one pending request."""

    decision: str


@dataclass(frozen=True, slots=True)
class ToolDecision:
    """Whether one deferred tool call may run."""

    tool_call_id: str
    approved: bool


@dataclass(frozen=True, slots=True)
class HistoryGap:
    """Why the model no longer sees the lane's older turns, and how many recent ones it does."""

    reason: Literal["trim", "compaction"]
    kept_turns: int


@dataclass(frozen=True, slots=True)
class TurnContext:
    """Inputs for one ``run_turn`` call."""

    agent: AgentRecord
    text: str
    bot: BotRecord | None = None
    job_id: str = ""
    turn_id: str | None = None
    message_history: list[object] | None = None
    approvals: tuple[ToolDecision, ...] | None = None
    ephemeral: bool = False
    routine_silence: bool = False
    report_context: Callable[[int | None, int | None, bool], Awaitable[None]] | None = None
    query: str | None = None
    """The message alone, when ``text`` wraps it in a handoff. Stored text is searched with it."""
    report_recall: Callable[[RecallReport], Awaitable[None]] | None = None
    history_gap: HistoryGap | None = None
    """Set when older turns of the lane are missing from what this turn sends."""


class Runtime(Protocol):
    """One model backend. ``run_turn`` yields sevn events, not provider types."""

    async def open(self, agent: AgentRecord) -> SessionRef: ...

    def run_turn(self, turn: TurnContext) -> AsyncIterator[RuntimeEvent]: ...

    async def answer(self, pending_id: str, answer: PendingAnswer) -> None: ...

    async def interrupt(self, agent_id: str) -> None: ...

    async def close(self, agent_id: str) -> None: ...
