"""CDP message types, the protocol error, and JSON narrowing helpers."""

from __future__ import annotations

from typing import cast

type CDPMessage = dict[str, object]


class CDPError(RuntimeError):
    """A CDP command returned an ``error`` reply."""

    def __init__(
        self,
        method: str,
        *,
        code: int | None = None,
        message: str = "",
        data: object = None,
    ) -> None:
        detail = f"{method} failed"
        if code is not None:
            detail += f" [{code}]"
        if message:
            detail += f": {message}"
        super().__init__(detail)
        self.method = method
        self.code = code
        self.message = message
        self.data = data


def as_object(value: object) -> CDPMessage:
    """``value`` when it is a JSON object, else an empty one."""
    if isinstance(value, dict):
        return cast("CDPMessage", value)
    return {}


def as_list(value: object) -> list[object]:
    """``value`` when it is a JSON array, else an empty one."""
    if isinstance(value, list):
        return cast("list[object]", value)
    return []


def as_str(value: object) -> str:
    """``value`` when it is a string, else ``""``."""
    return value if isinstance(value, str) else ""


def as_int(value: object) -> int | None:
    """``value`` when it is an integer (not a bool), else ``None``."""
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None
