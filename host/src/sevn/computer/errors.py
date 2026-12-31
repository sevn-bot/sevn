"""Typed computer-use failures with stable codes (plan 0060)."""

from __future__ import annotations

from typing import Literal

type ComputerCode = Literal[
    "unsupported_platform",
    "checksum_mismatch",
    "invalid_archive",
    "download_failed",
    "install_failed",
    "not_installed",
    "permission_denied",
    "driver_unavailable",
    "disabled",
    "approval_required",
    "approval_denied",
    "unknown_tool",
    "action_failed",
    "paused_by_user",
    "invalid_params",
    "not_found",
    "not_interactive",
]


class ComputerError(Exception):
    """A refused or failed computer-use operation."""

    code: ComputerCode
    message: str

    def __init__(self, code: ComputerCode, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
