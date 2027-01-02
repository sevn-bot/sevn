"""Redact registered values before returning tools' content to runtimes."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import cast

from pydantic import BaseModel
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.messages import ToolCallPart, ToolReturn, UserContent
from pydantic_ai.tools import RunContext, ToolDefinition

from sevn.log import redact_string
from sevn.secrets.registry import registered_secrets


def redact_tool_result(result: object) -> object:
    if isinstance(result, str):
        return redact_string(result)
    if isinstance(result, bytes):
        for value, name in registered_secrets():
            result = result.replace(value.encode(), f"«redacted:{name}»".encode())
        return result
    if isinstance(result, ToolReturn):
        result = cast("ToolReturn[object]", result)
        return replace(
            result,
            return_value=redact_tool_result(result.return_value),
            content=cast("str | Sequence[UserContent] | None", redact_tool_result(result.content)),
            metadata=redact_tool_result(result.metadata),
        )
    if isinstance(result, BaseModel):
        value: object = result.model_dump(mode="python")
        return redact_tool_result(value)
    if isinstance(result, Mapping):
        entries = cast("Mapping[object, object]", result)
        return {
            redact_string(str(key)): redact_tool_result(value) for key, value in entries.items()
        }
    if isinstance(result, list):
        return [redact_tool_result(value) for value in cast("list[object]", result)]
    if isinstance(result, tuple):
        return tuple(redact_tool_result(value) for value in cast("tuple[object, ...]", result))
    return result


class RedactToolResults(AbstractCapability[None]):
    async def after_tool_execute(
        self,
        ctx: RunContext[None],
        *,
        call: ToolCallPart,
        tool_def: ToolDefinition,
        args: object,
        result: object,
    ) -> object:
        return redact_tool_result(result)
