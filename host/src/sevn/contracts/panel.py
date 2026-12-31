"""Read-only workspace and activity views for the app shell."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class WorkspacePath(BaseModel):
    model_config = ConfigDict(extra="forbid")
    bot_id: str
    path: str = Field(default="", max_length=4096)


class FileEntry(BaseModel):
    name: str
    kind: Literal["file", "directory"]
    size: int


class FilesList(BaseModel):
    entries: list[FileEntry]


class FilePreview(BaseModel):
    text: str


class HistoryParams(BaseModel):
    model_config = ConfigDict(extra="forbid")
    bot_id: str
    agent_id: str | None = None
    limit: int = Field(default=100, ge=1, le=200)


class ToolAction(BaseModel):
    seq: int
    turn_id: str
    agent_id: str
    kind: str
    name: str
    output: str = ""
    exit_code: int | None = None


class ContextUsage(BaseModel):
    agent_id: str
    turn_id: str
    used_tokens: int | None
    window_tokens: int | None
    compactions: list[str]


type RecallSource = Literal["memory", "history"]
type RecallMode = Literal["query", "fallback", "whole", "all", "none", "error"]


class RecallUsage(BaseModel):
    """What one turn's prompt gained from stored text (``turn.recall``): ids and sizes only.

    ``mode`` says how it was chosen: by the message (``query``), the newest for a message
    without usable words (``fallback``), a small set sent whole (``whole``), selection turned
    off (``all``), nothing qualified (``none``) or a failed search (``error``).
    """

    bot_id: str
    agent_id: str
    turn_id: str
    source: RecallSource
    mode: RecallMode
    injected: list[str]
    skipped: list[str]
    candidates: int
    budget_bytes: int
    used_bytes: int


class HistoryResult(BaseModel):
    actions: list[ToolAction]
    context: ContextUsage | None = None
