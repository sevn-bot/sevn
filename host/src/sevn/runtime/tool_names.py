"""Provider-safe tool names at the model boundary (plan 0085 D12).

Anthropic and OpenAI accept tool names matching ``^[a-zA-Z0-9_-]{1,128}$`` only, while sevn's
native tools are dotted (``files.attach``, ``device.camera.photo``). ``provider_safe`` wraps a
model so that only what goes to the provider carries aliases: tool definitions and the tool names
in the history are renamed on the way out, and tool calls are renamed back on the way in, streamed
and final. Everything inside sevn keeps the dotted names.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Iterable, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import TYPE_CHECKING, Any, cast

from pydantic_ai.messages import (
    BaseToolReturnPart,
    FinalResultEvent,
    ModelMessage,
    ModelResponse,
    ModelResponsePart,
    ModelResponseStreamEvent,
    PartDeltaEvent,
    PartEndEvent,
    PartStartEvent,
    RetryPromptPart,
    ToolCallPart,
    ToolCallPartDelta,
    ToolReturnPart,
)
from pydantic_ai.models import Model, ModelRequestParameters, StreamedResponse
from pydantic_ai.models.wrapper import WrapperModel

if TYPE_CHECKING:
    from pydantic_ai.settings import ModelSettings
    from pydantic_ai.tools import RunContext
    from pydantic_ai.usage import RequestUsage

PROVIDER_TOOL_NAME = re.compile(r"^[a-zA-Z0-9_-]{1,128}$")
_MAX = 128
_UNSAFE_CHAR = re.compile(r"[^a-zA-Z0-9_-]")

type Rename = Callable[[str], str]


def provider_name(name: str) -> str:
    """The alias ``name`` gets when nothing collides: safe names unchanged, others made safe.

    Unsafe characters become ``_`` and the result is cut to 128 characters, so
    ``device.camera.photo`` reads as ``device_camera_photo`` to the model.
    """
    if PROVIDER_TOOL_NAME.fullmatch(name):
        return name
    base = _UNSAFE_CHAR.sub("_", name)[:_MAX]
    return base or "_"


def _hashed(name: str, attempt: int) -> str:
    """A collision fallback: the readable alias plus a digest of the name (and attempt)."""
    digest = hashlib.sha256(f"{attempt}:{name}".encode()).hexdigest()[:10]
    return f"{provider_name(name)[: _MAX - len(digest) - 1]}_{digest}"


class ToolNameMap:
    """An injective alias map over a set of tool names, built for one model request."""

    def __init__(self, names: Iterable[str]) -> None:
        unique = set(names)
        self._alias: dict[str, str] = {}
        self._original: dict[str, str] = {}
        for name in sorted(unique):
            if PROVIDER_TOOL_NAME.fullmatch(name):
                self._bind(name, name)
        for name in sorted(unique - self._alias.keys()):
            alias = provider_name(name)
            attempt = 0
            while alias in self._original:
                alias = _hashed(name, attempt)
                attempt += 1
            self._bind(name, alias)

    def _bind(self, name: str, alias: str) -> None:
        self._alias[name] = alias
        self._original[alias] = name

    def alias(self, name: str) -> str:
        """The provider-safe name for ``name``."""
        found = self._alias.get(name)
        return found if found is not None else provider_name(name)

    def original(self, alias: str) -> str:
        """The sevn name behind ``alias``; any other string comes back unchanged."""
        return self._original.get(alias, alias)


# --- renaming messages ---------------------------------------------------------------------------


def _discovered(part: object) -> list[dict[str, Any]] | None:
    """The ``discovered_tools`` matches of a tool-search return, if ``part`` is one."""
    if not isinstance(part, BaseToolReturnPart):
        return None
    content = cast("object", part.content)
    if not isinstance(content, dict):
        return None
    matches = cast("dict[str, object]", content).get("discovered_tools")
    if not isinstance(matches, list):
        return None
    return [
        cast("dict[str, Any]", match)
        for match in cast("list[object]", matches)
        if isinstance(match, dict)
    ]


def _part_names(part: object) -> Iterator[str]:
    if isinstance(part, ToolCallPart | ToolReturnPart):
        yield part.tool_name
    elif isinstance(part, RetryPromptPart) and part.tool_name is not None:
        yield part.tool_name
    for match in _discovered(part) or ():
        name = match.get("name")
        if isinstance(name, str):
            yield name


def _rename_part[P](part: P, rename: Rename) -> P:
    renamed: Any = part
    if isinstance(part, ToolCallPart | ToolReturnPart):
        renamed = replace(part, tool_name=rename(part.tool_name))
    elif isinstance(part, RetryPromptPart) and part.tool_name is not None:
        renamed = replace(part, tool_name=rename(part.tool_name))
    matches = _discovered(renamed)
    if matches is not None:
        tool_return = cast("BaseToolReturnPart", renamed)
        content = dict(cast("dict[str, Any]", tool_return.content))
        content["discovered_tools"] = [_rename_match(match, rename) for match in matches]
        renamed = replace(tool_return, content=content)
    return cast("P", renamed)


def _rename_match(match: dict[str, Any], rename: Rename) -> dict[str, Any]:
    name = match.get("name")
    return {**match, "name": rename(name)} if isinstance(name, str) else match


def _rename_message(message: ModelMessage, rename: Rename) -> ModelMessage:
    parts = cast("list[Any]", list(message.parts))
    return replace(message, parts=[_rename_part(part, rename) for part in parts])


def _rename_response(response: ModelResponse, rename: Rename) -> ModelResponse:
    return replace(response, parts=[_rename_part(part, rename) for part in response.parts])


def _rename_event(event: ModelResponseStreamEvent, rename: Rename) -> ModelResponseStreamEvent:
    if isinstance(event, PartStartEvent | PartEndEvent):
        part: ModelResponsePart = _rename_part(event.part, rename)
        return replace(event, part=part)
    if isinstance(event, PartDeltaEvent) and isinstance(event.delta, ToolCallPartDelta):
        delta = event.delta
        if delta.tool_name_delta is not None:
            renamed = replace(delta, tool_name_delta=rename(delta.tool_name_delta))
            return replace(event, delta=renamed)
        return event
    if isinstance(event, FinalResultEvent) and event.tool_name is not None:
        return replace(event, tool_name=rename(event.tool_name))
    return event


# --- the outgoing request ------------------------------------------------------------------------


def _request_names(messages: list[ModelMessage], params: ModelRequestParameters) -> Iterator[str]:
    for tool in (*params.function_tools, *params.output_tools):
        yield tool.name
    yield from params.revealed_tool_names
    yield from (params.tool_visibility or {})
    for message in messages:
        for part in message.parts:
            yield from _part_names(part)


def _outgoing(
    messages: list[ModelMessage], params: ModelRequestParameters
) -> tuple[ToolNameMap, list[ModelMessage], ModelRequestParameters]:
    names = ToolNameMap(_request_names(messages, params))
    alias = names.alias
    visibility = params.tool_visibility
    safe_params = replace(
        params,
        function_tools=[replace(tool, name=alias(tool.name)) for tool in params.function_tools],
        output_tools=[replace(tool, name=alias(tool.name)) for tool in params.output_tools],
        revealed_tool_names={alias(name) for name in params.revealed_tool_names},
        tool_visibility=None
        if visibility is None
        else {alias(name): value for name, value in visibility.items()},
    )
    return names, [_rename_message(message, alias) for message in messages], safe_params


# --- the wrapper ---------------------------------------------------------------------------------


@dataclass
class _ProviderSafeStream(StreamedResponse):
    """The wrapped model's stream with tool calls renamed back, event by event as they flow."""

    inner: StreamedResponse = field(kw_only=True)
    names: ToolNameMap = field(kw_only=True)

    def __aiter__(self) -> AsyncIterator[ModelResponseStreamEvent]:
        # The inner stream already adds part-end and final-result events; map them as they come.
        if self._event_iterator is None:
            self._event_iterator = self._get_event_iterator()
        return self._event_iterator

    async def _get_event_iterator(self) -> AsyncIterator[ModelResponseStreamEvent]:
        async for event in self.inner:
            mapped = _rename_event(event, self.names.original)
            if isinstance(mapped, FinalResultEvent):
                self.final_result_event = mapped
            yield mapped

    def get(self) -> ModelResponse:
        return _rename_response(self.inner.get(), self.names.original)

    async def cancel(self) -> None:
        await self.inner.cancel()

    async def close_stream(self) -> None:
        await self.inner.close_stream()

    def get_stream_cancel_errors(self) -> tuple[type[BaseException], ...]:
        return self.inner.get_stream_cancel_errors()

    def time_to_first_chunk(self, request_start: float) -> float | None:
        return self.inner.time_to_first_chunk(request_start)

    @property
    def cancelled(self) -> bool:
        return self.inner.cancelled

    @property
    def usage(self) -> RequestUsage:
        return self.inner.usage

    @property
    def model_name(self) -> str:
        return self.inner.model_name

    @property
    def provider_name(self) -> str | None:
        return self.inner.provider_name

    @property
    def provider_url(self) -> str | None:
        return self.inner.provider_url

    @property
    def timestamp(self) -> datetime:
        return self.inner.timestamp


class ProviderSafeModel(WrapperModel):
    """Send provider-safe tool names to the wrapped model and map its answers back.

    Other attributes (``stream_function`` of a ``FunctionModel`` included) forward to the wrapped
    model, so the runtime still sees whether it can stream.
    """

    async def request(
        self,
        messages: list[ModelMessage],
        model_settings: ModelSettings | None,
        model_request_parameters: ModelRequestParameters,
    ) -> ModelResponse:
        names, safe_messages, safe_params = _outgoing(messages, model_request_parameters)
        response = await self.wrapped.request(safe_messages, model_settings, safe_params)
        return _rename_response(response, names.original)

    async def count_tokens(
        self,
        messages: list[ModelMessage],
        model_settings: ModelSettings | None,
        model_request_parameters: ModelRequestParameters,
    ) -> RequestUsage:
        _, safe_messages, safe_params = _outgoing(messages, model_request_parameters)
        return await self.wrapped.count_tokens(safe_messages, model_settings, safe_params)

    @asynccontextmanager
    async def request_stream(
        self,
        messages: list[ModelMessage],
        model_settings: ModelSettings | None,
        model_request_parameters: ModelRequestParameters,
        run_context: RunContext[Any] | None = None,
    ) -> AsyncGenerator[StreamedResponse]:
        names, safe_messages, safe_params = _outgoing(messages, model_request_parameters)
        async with self.wrapped.request_stream(
            safe_messages, model_settings, safe_params, run_context
        ) as inner:
            yield _ProviderSafeStream(
                model_request_parameters=model_request_parameters, inner=inner, names=names
            )


def provider_safe(model: Model) -> Model:
    """Wrap ``model`` so providers only ever see tool names matching ``PROVIDER_TOOL_NAME``."""
    if isinstance(model, ProviderSafeModel):
        return model
    return ProviderSafeModel(model)
