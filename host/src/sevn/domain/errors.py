"""Domain failures the API maps onto protocol errors."""

from __future__ import annotations

from typing import Literal

type DomainCode = Literal[
    "not_found",
    "invalid_params",
    "pending_resolved",
    "pinned_budget",
    "memory_locked",
    "revision_conflict",
    "path_outside_workspace",
    "path_locked",
    "over_ceiling",
    "sudo_disabled",
    "sudo_unavailable",
    "hop_limit",
    "sender_loop",
    "delegate_depth",
    "access_widening",
    "bot_count_limit",
    "creation_depth_limit",
    "rate_limited",
    "not_creator",
    "forbidden",
]


class DomainError(Exception):
    """A refused bot or agent operation with a stable code."""

    code: DomainCode
    message: str
    data: dict[str, object] | None

    def __init__(
        self,
        code: DomainCode,
        message: str,
        data: dict[str, object] | None = None,
    ) -> None:
        self.code = code
        self.message = message
        self.data = data
        super().__init__(message)
