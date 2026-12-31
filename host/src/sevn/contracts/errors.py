"""Protocol error codes and the wire error body (D14)."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict

type ErrorCode = Literal[
    "protocol_error",
    "unauthorized",
    "forbidden",
    "confirm_required",
    "method_not_found",
    "invalid_params",
    "invalid_ui",
    "app_invalid",
    "app_not_found",
    "app_too_large",
    "surface_closed",
    "not_found",
    "op_id_required",
    "op_in_progress",
    "op_mismatch",
    "pending_resolved",
    "pinned_budget",
    "memory_locked",
    "revision_conflict",
    "path_outside_workspace",
    "path_locked",
    "file_too_large",
    "over_ceiling",
    "sudo_disabled",
    "sudo_unavailable",
    "resync_required",
    "secrets_locked",
    "secrets_unavailable",
    "rate_limited",
    "voice_unavailable",
    "not_interactive",
    "needs_permission",
    "not_available",
    "control_unavailable",
    "unsupported_platform",
    "input_failed",
    "invalid_oauth_state",
    "oauth_failed",
    "hop_limit",
    "sender_loop",
    "delegate_depth",
    "access_widening",
    "bot_count_limit",
    "creation_depth_limit",
    "not_creator",
    "last_owner",
    "device_offline",
    "device_refused",
    "device_timeout",
    "link_unavailable",
    "internal",
]

type JsonValue = str | int | float | bool | list[JsonValue] | dict[str, JsonValue] | None
type JsonObject = dict[str, JsonValue]


class ProtocolError(Exception):
    """A protocol failure with a stable code, message, and optional data."""

    code: ErrorCode

    def __init__(self, code: ErrorCode, message: str, data: JsonObject | None = None) -> None:
        self.code = code
        self.message = message
        self.data = data
        super().__init__(message)

    def dump(self) -> dict[str, object]:
        body: dict[str, object] = {"code": self.code, "message": self.message}
        if self.data is not None:
            body["data"] = self.data
        return body


class ErrorBody(BaseModel):
    """`res.e` object: code, message, and optional data."""

    model_config = ConfigDict(extra="ignore")

    code: str
    message: str
    data: JsonObject | None = None
