"""Typed browser failures with stable codes (plan 0060).

Tools turn a :class:`BrowserError` into ``{"error": code, "message": …}`` for the model.
"""

from __future__ import annotations

from typing import Literal

type BrowserCode = Literal[
    "invalid_params",
    "chrome_not_found",
    "chrome_start_failed",
    "stale_ref",
    "approval_required",
    "not_found",
    "not_interactive",
    "assist_unavailable",
    "assist_timeout",
    "origin_scripted",
    "disabled",
]


class BrowserError(Exception):
    """A refused or failed browser operation."""

    code: BrowserCode
    message: str

    def __init__(self, code: BrowserCode, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
