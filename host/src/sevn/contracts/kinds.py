"""Shared literals for bot and agent records (D2, D9, D13)."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import StringConstraints

type RuntimeName = (
    Literal["pydantic_ai", "claude", "codex", "opencode"]
    | Annotated[str, StringConstraints(pattern=r"^acp:[a-z0-9][a-z0-9-]{0,62}$")]
)
type AccessName = Literal["workspace", "full", "isolated"]
type ApprovalPolicy = Literal["ask", "auto", "allow_all"]
type NetworkFlag = Literal["on", "off"]
type AgentStatus = Literal["running", "waiting", "idle", "done", "archived"]
