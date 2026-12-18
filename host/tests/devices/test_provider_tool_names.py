"""Provider-safe tool names at the model boundary (plan 0085 D12).

Anthropic and OpenAI accept tool names matching ``^[a-zA-Z0-9_-]{1,128}$`` only. sevn's native
tools are dotted (``files.attach``, ``system.info``, ``device.camera.photo``), so every
real-provider turn with tools failed with HTTP 400. A ``FunctionModel`` accepts any name, which is
why the rest of the suite never saw it.

Contract pinned here (see ``.ignorelocal/test-plans/0085-device-capabilities.md``, "D12"):

- ``sevn.runtime.tool_names``:
  - ``PROVIDER_TOOL_NAME``: compiled ``^[a-zA-Z0-9_-]{1,128}$``.
  - ``provider_name(name) -> str``: the alias a name gets when nothing collides. A name that
    already matches the pattern is returned unchanged; any other name gets a deterministic alias
    that matches it.
  - ``ToolNameMap(names)``: ``alias(name)`` is ``provider_name(name)`` unless that collides with
    another name of the map, and is injective over ``names``; ``original(alias)`` inverts it and
    returns any other string unchanged (a scripted model calling the dotted name still runs it).
  - ``provider_safe(model) -> Model``: a wrapper that renames tool definitions and every tool name
    in the message history sent to ``model`` (including the tools a ``search_tools`` return lists),
    and renames tool calls back in what comes back, streamed and final.
- ``sevn.runtime.models.resolve_model`` returns ``provider_safe(...)`` of every model it
  resolves, the ``use_model`` override included, so a scripted model sees the provider's view.
- Inside sevn every name stays dotted: tool registration, stored ``model_messages``, pending rows
  and cards, audit ``action``, ``turn.step`` events.
"""

from __future__ import annotations

import base64
import json
import re
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from support.chat import fetch_all
from support.device_world import (
    World,
    device_world,
    finished_turn,
    grant,
    ok_call,
    online,
    waiting_pending,
)
from support.devices import FakeDevice, audit_rows
from support.pairing import call, op_id

pytestmark = pytest.mark.xfail(strict=False, reason="green after D12")

SAFE = re.compile(r"^[a-zA-Z0-9_-]{1,128}$")
PHOTO_TOOL = "device.camera.photo"
PHOTO = b"\xff\xd8\xff\xe0d12-fixture-jpeg\x00\x01"

type Step = dict[str, Any]


# --- a scripted model that keeps the provider's view -------------------------------------------


@dataclass
class Seen:
    """What each model request carried: tool definition names and the raw history."""

    tools: list[list[str]] = field(default_factory=list)
    messages: list[list[Any]] = field(default_factory=list)


def scripted(pages: Sequence[Sequence[Step]], *, stream: bool = True) -> tuple[Any, Seen]:
    """A ``FunctionModel`` answering one page per request (the last page repeats).

    ``stream=False`` gives a model without ``stream_function``, so the runtime takes its
    non-streaming path.
    """
    from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
    from pydantic_ai.models.function import DeltaToolCall, FunctionModel

    seen = Seen()
    index = 0

    def _page(messages: list[Any], info: Any) -> list[Step]:
        nonlocal index
        seen.tools.append(
            [tool.name for tool in info.function_tools] + [tool.name for tool in info.output_tools]
        )
        seen.messages.append(list(messages))
        chosen = pages[min(index, len(pages) - 1)]
        index += 1
        return list(chosen)

    async def respond(messages: list[Any], info: Any) -> ModelResponse:
        parts: list[Any] = []
        for position, step in enumerate(_page(messages, info)):
            if step["kind"] == "tool":
                parts.append(
                    ToolCallPart(
                        tool_name=step["name"],
                        args=dict(step.get("args") or {}),
                        tool_call_id=step.get("id", f"call_{position}"),
                    )
                )
            else:
                parts.append(TextPart(content=step["text"]))
        return ModelResponse(parts=parts)

    async def stream_fn(messages: list[Any], info: Any) -> AsyncIterator[Any]:
        for position, step in enumerate(_page(messages, info)):
            if step["kind"] == "tool":
                yield {
                    position: DeltaToolCall(
                        name=step["name"],
                        json_args=json.dumps(step.get("args") or {}),
                        tool_call_id=step.get("id", f"call_{position}"),
                    )
                }
            else:
                yield step["text"]

    if stream:
        return FunctionModel(respond, stream_function=stream_fn, model_name="d12"), seen
    return FunctionModel(respond, model_name="d12"), seen


def tool(name: str, args: dict[str, Any] | None = None, *, call_id: str = "call_d12") -> Step:
    return {"kind": "tool", "name": name, "args": args or {}, "id": call_id}


def text(value: str = "Done.") -> Step:
    return {"kind": "text", "text": value}


def history_names(messages: Sequence[Any]) -> list[str]:
    """Every tool name in a history: calls, returns, retries, and ``search_tools`` matches."""
    from pydantic_ai.messages import RetryPromptPart, ToolCallPart, ToolReturnPart

    found: list[str] = []
    for message in messages:
        for part in getattr(message, "parts", ()):
            if isinstance(part, ToolCallPart | ToolReturnPart):
                found.append(part.tool_name)
            elif isinstance(part, RetryPromptPart) and part.tool_name is not None:
                found.append(part.tool_name)
            if isinstance(part, ToolReturnPart) and isinstance(part.content, dict):
                content: dict[str, Any] = part.content  # pyright: ignore[reportUnknownVariableType]
                found.extend(str(match["name"]) for match in content.get("discovered_tools", []))
    return found


def unsafe(names: Sequence[str]) -> list[str]:
    return [name for name in names if not SAFE.fullmatch(name)]


def stored_tool_names(model_messages: list[dict[str, Any]]) -> list[str]:
    """Tool names in a turn's stored ``model_messages`` (JSON form)."""
    return [
        part["tool_name"]
        for message in model_messages
        for part in message.get("parts", [])
        if part.get("part_kind") in {"tool-call", "tool-return", "retry-prompt"}
        and part.get("tool_name")
    ]


def step_event_names(home: Path) -> list[str]:
    rows = fetch_all(home, "SELECT payload FROM events WHERE type = 'turn.step'")
    return [str(json.loads(row["payload"]).get("name")) for row in rows]


async def send(world: World, model: Any, message: str = "use the phone") -> None:
    from sevn.runtime.models import use_model
    from sevn.runtime.worker import bind

    use_model(model)
    bind(world.host.hub)
    await ok_call(world.owner, "messages.send", bot_id=world.bot_id, text=message)


def uploading(client: Any, uploaded: list[str]) -> Any:
    """A device that uploads a photo for each call and answers with its attachment id."""

    async def respond(frame: dict[str, Any]) -> dict[str, Any]:
        res = await call(
            client,
            "device.upload",
            {
                "call_id": frame["call_id"],
                "name": "photo.jpg",
                "mime": "image/jpeg",
                "data": base64.b64encode(PHOTO).decode("ascii"),
                "op_id": op_id(),
            },
        )
        assert "r" in res, res
        uploaded.append(res["r"]["attachment_id"])
        return {"data": {"width": 640}, "attachment_ids": [res["r"]["attachment_id"]]}

    return respond


# --- (4) the alias mapping -----------------------------------------------------------------------


def _registered_native_names() -> set[str]:
    from sevn.tools.registry import _toolsets, register_feature_tools

    register_feature_tools()
    names: set[str] = set()
    for registered in _toolsets.values():
        names |= registered.eager | registered.deferred | registered.contextual
    return names


def test_the_pattern_is_the_provider_pattern() -> None:
    from sevn.runtime.tool_names import PROVIDER_TOOL_NAME

    assert PROVIDER_TOOL_NAME.pattern == SAFE.pattern


def test_every_registered_native_name_has_a_safe_reversible_alias() -> None:
    from sevn.runtime.tool_names import ToolNameMap

    names = _registered_native_names()
    dotted = {name for name in names if not SAFE.fullmatch(name)}
    assert {"files.attach", "system.info", "device.list", PHOTO_TOOL} <= dotted, (
        "the registry walk found the dotted native tools"
    )
    mapping = ToolNameMap(names)
    aliases = {name: mapping.alias(name) for name in sorted(names)}
    assert unsafe(list(aliases.values())) == []
    assert len(set(aliases.values())) == len(aliases), "two tools share an alias"
    assert {name: mapping.original(alias) for name, alias in aliases.items()} == {
        name: name for name in aliases
    }
    assert all(aliases[name] == name for name in names - dotted), "safe names stay as they are"


@pytest.mark.parametrize(
    "names",
    [
        ["files.attach", "files_attach", "files-attach", "files__attach", "files_2Eattach"],
        ["a.b", "a_b", "a-b", "a.b.c", "a_b_c", "a.b_c", "a_b.c"],
        ["x." * 100, "x." * 99 + "y", "x_" * 100, "x" * 128],
        ["café.tool", "cafe.tool", "cafe_tool", "日本.ツール"],
        ["device.camera.photo", "search_tools", "github_create-issue"],
    ],
    ids=["near-twins", "nested-dots", "longer-than-128", "unicode", "mixed-with-mcp"],
)
def test_aliases_are_collision_safe_and_reversible(names: list[str]) -> None:
    from sevn.runtime.tool_names import ToolNameMap

    mapping = ToolNameMap(names)
    aliases = [mapping.alias(name) for name in names]
    assert unsafe(aliases) == []
    assert len(set(aliases)) == len(names)
    assert [mapping.original(alias) for alias in aliases] == names
    for name, alias in zip(names, aliases, strict=True):
        if SAFE.fullmatch(name):
            assert alias == name


@pytest.mark.parametrize(
    "name", ["search_tools", "read_file", "github_create-issue", "delegate", "a" * 128]
)
def test_a_safe_name_is_its_own_alias(name: str) -> None:
    from sevn.runtime.tool_names import ToolNameMap, provider_name

    assert provider_name(name) == name
    assert ToolNameMap([name]).alias(name) == name


@pytest.mark.parametrize(
    "name", ["files.attach", "system.info", "device.list", PHOTO_TOOL, "x." * 100]
)
def test_provider_name_is_deterministic_and_safe(name: str) -> None:
    from sevn.runtime.tool_names import ToolNameMap, provider_name

    alias = provider_name(name)
    assert SAFE.fullmatch(alias)
    assert alias != name
    assert provider_name(name) == alias
    assert ToolNameMap([name, "read_file"]).alias(name) == alias, "no collision, default alias"


def test_original_passes_unknown_names_through() -> None:
    """A dotted name from a scripted model, or a name the map never saw, comes back as is."""
    from sevn.runtime.tool_names import ToolNameMap

    mapping = ToolNameMap(["files.attach"])
    assert mapping.original("files.attach") == "files.attach"
    assert mapping.original("not_registered") == "not_registered"


# --- the wrapper on resolve_model, without a host ------------------------------------------------


@pytest.mark.parametrize("stream", [True, False], ids=["stream", "final"])
async def test_resolve_model_aliases_the_override_both_ways(stream: bool) -> None:
    from pydantic_ai import Agent, Tool
    from pydantic_ai.messages import PartStartEvent, ToolCallPart
    from sevn.runtime.models import resolve_model, use_model
    from sevn.runtime.tool_names import provider_name

    alias = provider_name("files.attach")
    ran: list[str] = []

    def attach(path: str) -> str:
        ran.append(path)
        return "attached"

    model, seen = scripted([[tool(alias, {"path": "notes.txt"})], [text()]], stream=stream)
    use_model(model)
    try:
        agent = Agent(
            resolve_model("anthropic:claude-haiku-4-5"), tools=[Tool(attach, name="files.attach")]
        )
        streamed: list[str] = []
        messages: list[Any] = []
        if stream:
            async with agent.run_stream_events("attach notes") as events:
                async for event in events:
                    if isinstance(event, PartStartEvent) and isinstance(event.part, ToolCallPart):
                        streamed.append(event.part.tool_name)
                    result = getattr(event, "result", None)
                    if result is not None:
                        messages = result.all_messages()
        else:
            messages = (await agent.run("attach notes")).all_messages()
    finally:
        use_model(None)
    assert ran == ["notes.txt"], "the alias ran the dotted tool"
    assert seen.tools[0] == [alias]
    assert unsafe(history_names(seen.messages[-1])) == []
    assert alias in history_names(seen.messages[-1])
    assert set(history_names(messages)) == {"files.attach"}, "the run's own messages stay dotted"
    if stream:
        assert streamed == ["files.attach"], "streamed tool calls are mapped back too"


# --- (1) tool definitions in every request --------------------------------------------------------


async def test_a_plain_bot_turn_offers_only_safe_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.runtime.tool_names import provider_name

    model, seen = scripted([[text("Hello.")]])
    async with device_world(tmp_path, monkeypatch) as world:
        await send(world, model, "hi")
        await finished_turn(world)
    assert seen.tools, "the model was asked"
    offered = seen.tools[0]
    assert unsafe(offered) == []
    assert provider_name("files.attach") in offered
    assert provider_name("system.info") in offered
    assert "files.attach" not in offered


@pytest.mark.parametrize(
    "queries",
    [["device.camera.photo"], ["camera"], ["device"], ["zzz-matches-nothing"]],
    ids=["dotted-query", "word", "prefix", "no-match"],
)
async def test_device_tools_found_by_search_are_offered_with_safe_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, queries: list[str]
) -> None:
    """Whatever ``search_tools`` returns, each later request offers and lists only safe names."""
    model, seen = scripted(
        [[tool("search_tools", {"queries": queries}, call_id="call_search")], [text()]]
    )
    async with device_world(tmp_path, monkeypatch) as world:
        await grant(world, "device.camera")
        fake = FakeDevice(await online(world, ["device.camera"])).start()
        try:
            await send(world, model)
            await finished_turn(world)
        finally:
            await fake.stop()
    assert len(seen.tools) >= 2, "search_tools ran and the model was asked again"
    for offered in seen.tools:
        assert unsafe(offered) == []
    found = history_names(seen.messages[-1])
    assert "search_tools" in found
    assert unsafe(found) == []
    assert set(found) - {"search_tools"} <= set(seen.tools[-1]), (
        "every discovered tool is named as the model will call it"
    )


async def test_the_dotted_query_reveals_the_aliased_photo_tool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.runtime.tool_names import provider_name

    model, seen = scripted(
        [
            [tool("search_tools", {"queries": ["device.camera.photo"]}, call_id="call_search")],
            [text()],
        ]
    )
    async with device_world(tmp_path, monkeypatch) as world:
        await grant(world, "device.camera")
        fake = FakeDevice(await online(world, ["device.camera"])).start()
        try:
            await send(world, model)
            await finished_turn(world)
        finally:
            await fake.stop()
    assert provider_name(PHOTO_TOOL) in seen.tools[-1]
    assert provider_name("device.list") in seen.tools[-1]
    assert provider_name(PHOTO_TOOL) in history_names(seen.messages[-1])


# --- (2) history sent to the model, including a resumed turn -------------------------------------


async def test_tool_calls_in_the_history_sent_to_the_model_are_safe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dotted call (a scripted model may still send one) is aliased in the next request."""
    model, seen = scripted([[tool("system.info", call_id="call_info")], [text()]])
    async with device_world(tmp_path, monkeypatch) as world:
        await send(world, model, "what machine is this")
        turn = await finished_turn(world)
    assert len(seen.messages) == 2
    names = history_names(seen.messages[1])
    assert len(names) >= 2, "the call and its result are in the history"
    assert unsafe(names) == []
    assert "system.info" in stored_tool_names(turn["model_messages"]), "stored dotted"


async def test_a_resumed_turn_sends_only_safe_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with device_world(tmp_path, monkeypatch) as world:
        model, seen = scripted(
            [
                [tool("search_tools", {"queries": ["camera"]}, call_id="call_search")],
                [tool(PHOTO_TOOL, {"device": world.phone.id}, call_id="call_photo")],
                [text()],
            ]
        )
        fake = FakeDevice(await online(world, ["device.camera"])).start()
        try:
            await send(world, model)
            pending = await waiting_pending(world)
            before = len(seen.messages)
            await ok_call(
                world.owner, "pending.answer", pending_id=pending["id"], option_id="allow_once"
            )
            await finished_turn(world)
        finally:
            await fake.stop()
    assert len(fake.calls) == 1, "the approved call ran"
    resumed = seen.messages[before:]
    assert resumed, "the resumed turn asked the model again"
    for messages in resumed:
        ids = [
            getattr(part, "tool_call_id", None)
            for message in messages
            for part in getattr(message, "parts", ())
        ]
        assert "call_photo" in ids, "the answered call is in the resumed history"
        assert unsafe(history_names(messages)) == []
    for offered in seen.tools:
        assert unsafe(offered) == []


# --- (3) the alias runs the dotted tool; sevn keeps the dotted name -------------------------------


@pytest.mark.parametrize("stream", [True, False], ids=["stream", "final"])
async def test_calling_the_alias_runs_the_device_tool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stream: bool
) -> None:
    from sevn.runtime.tool_names import provider_name

    alias = provider_name(PHOTO_TOOL)
    async with device_world(tmp_path, monkeypatch) as world:
        model, seen = scripted(
            [
                [tool("search_tools", {"queries": ["camera"]}, call_id="call_search")],
                [tool(alias, {"device": world.phone.id}, call_id="call_photo")],
                [text()],
            ],
            stream=stream,
        )
        await grant(world, "device.camera")
        fake = FakeDevice(await online(world, ["device.camera"])).start()
        try:
            await send(world, model)
            turn = await finished_turn(world)
        finally:
            await fake.stop()
        rows = audit_rows(world.home, PHOTO_TOOL)
        steps = step_event_names(world.home)
        stray = audit_rows(world.home, alias)
    assert len(fake.calls) == 1, "the device got the photo call"
    assert fake.calls[0]["cap"] == "device.camera"
    assert fake.calls[0]["action"] == "photo"
    assert alias in seen.tools[-1]
    assert PHOTO_TOOL not in seen.tools[-1]
    stored = stored_tool_names(turn["model_messages"])
    assert stored.count(PHOTO_TOOL) == 2, "the stored call and its return are dotted"
    assert alias not in stored
    assert "Unknown tool name" not in str(turn["model_messages"])
    assert "retry-prompt" not in str(turn["model_messages"]), "the alias call needed no retry"
    assert [(row["action"], row["outcome"]) for row in rows] == [(PHOTO_TOOL, "ok")]
    assert stray == []
    assert alias not in steps
    if stream:
        assert PHOTO_TOOL in steps, "turn.step names the dotted tool"


# --- (5) a device card, end to end, through the alias ---------------------------------------------


async def test_a_device_card_flow_through_the_alias(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sevn.devices.uploads as uploads
    from sevn.runtime.tool_names import provider_name

    alias = provider_name(PHOTO_TOOL)
    async with device_world(tmp_path, monkeypatch) as world:
        model, seen = scripted(
            [
                [tool("search_tools", {"queries": ["camera"]}, call_id="call_search")],
                [tool(alias, {"device": world.phone.id}, call_id="call_photo")],
                [text()],
            ]
        )
        client = await online(world, ["device.camera"])
        uploaded: list[str] = []
        fake = FakeDevice(client, respond=uploading(client, uploaded)).start()
        try:
            await send(world, model)
            pending = await waiting_pending(world)
            [row] = fetch_all(
                world.home, "SELECT * FROM pending_requests WHERE id = ?", (pending["id"],)
            )
            await ok_call(
                world.owner, "pending.answer", pending_id=pending["id"], option_id="always"
            )
            turn = await finished_turn(world)
        finally:
            await fake.stop()
        grants = await call(
            world.owner,
            "device_grants.list",
            {"device_id": world.phone.id, "bot_id": world.bot_id},
        )
        rows = audit_rows(world.home, PHOTO_TOOL)
        steps = step_event_names(world.home)
        record = await uploads.lookup(uploaded[0]) if uploaded else None
    assert pending["name"] == PHOTO_TOOL, "the card's call keeps the dotted name"
    assert [option["id"] for option in pending["card"]["options"]] == [
        "allow_once",
        "always",
        "deny",
    ]
    assert alias not in json.dumps(pending)
    assert alias not in str(dict(row))
    assert "r" in grants, grants
    assert [item["cap"] for item in grants["r"]["grants"]] == ["device.camera"], "always granted"
    assert len(fake.calls) == 1
    assert len(uploaded) == 1
    assert record is not None
    assert record.turn_id == turn["id"], "the photo is attached to the turn"
    assert record.id in json.dumps(turn["model_messages"])
    stored = stored_tool_names(turn["model_messages"])
    assert PHOTO_TOOL in stored
    assert alias not in stored
    assert [(row["action"], row["outcome"]) for row in rows] == [(PHOTO_TOOL, "ok")]
    assert alias not in steps
    for messages in seen.messages:
        assert unsafe(history_names(messages)) == []
