"""An eval case cannot change anything outside its case folder (plan 0095, MC-5aec90).

Contract under test: while an agent is pinned to a case folder, only the tools in
``sevn.tools.case_guard.CASE_TOOLS`` run. Every other tool, also one registered later, is
offered with the same arguments and recorded, but not carried out. A runtime that brings
its own tools is refused.
"""

from __future__ import annotations

import inspect
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from support.chat import fetch_all
from support.evals import (
    clear_fakes,
    create_bot,
    evals_host,
    evals_toml,
    install_agent,
    runs,
    scores,
    write_dataset,
)

_AGENT = "agt_case"


@pytest.fixture(autouse=True)
def _fakes() -> Iterator[None]:
    try:
        yield
    finally:
        clear_fakes()


@pytest.fixture
def pinned(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    from sevn.domain.workspace import pin_workspace, unpin_workspace

    monkeypatch.setenv("SEVN_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("SEVN_WORKSPACES", str(tmp_path / "bots" / "workspaces"))
    root = tmp_path / "case"
    root.mkdir()
    pin_workspace(_AGENT, root)
    try:
        yield root
    finally:
        unpin_workspace(_AGENT)


# --- the guard ---------------------------------------------------------------------------


def _offered(agent_id: str) -> dict[str, Any]:
    from sevn.tools import registry

    registry.register_feature_tools()
    deps = registry.TurnDeps(
        bot_id="bot_x", agent_id=agent_id, turn_id="turn_x", routine_silence=True
    )
    found: dict[str, Any] = {}
    for item in registry._toolsets.values():  # every set, whatever bot it is for
        for factory in (item.factory, item.resumed):
            if factory is not None:
                found.update(registry.tool_functions(factory(deps)))
    return found


def _replaced(fn: Any) -> bool:
    """Whether the guard put its own function in front of the tool."""
    return inspect.unwrap(fn) is not fn


async def test_only_the_listed_tools_run_in_a_case(pinned: Path) -> None:
    """The list is spelled out here: adding a tool to it is a decision, not an accident."""
    live = {name for name, fn in _offered(_AGENT).items() if not _replaced(fn)}
    assert live == {
        "agent.list",
        "agent.read",
        "bot.get",
        "bot.list",
        "delegate",
        "edit_file",
        "files.attach",
        "grep",
        "history.read",
        "history.search",
        "list_dir",
        "memory.search",
        "read_file",
        "routine.list",
        "secret.list",
        "shell",
        "skill.list",
        "skill.read_file",
        "write_file",
    }


async def test_every_other_tool_keeps_its_arguments_and_says_it_did_not_run(pinned: Path) -> None:
    real = _offered("agt_other")
    case = _offered(_AGENT)
    assert case.keys() == real.keys()
    blocked = {name: fn for name, fn in case.items() if _replaced(fn)}
    for name in ("memory.save", "routine.create", "bot.message", "bot.create", "system.install"):
        assert name in blocked
    assert any(name.startswith("device.") for name in blocked)
    for name, fn in blocked.items():
        assert inspect.signature(fn) == inspect.signature(real[name]), name
        assert fn.__doc__ == real[name].__doc__, name
        assert not _replaced(real[name]), "an agent outside a case keeps its tools"
        assert "not carried out" in await fn(), name


async def test_a_tool_added_later_does_not_run_in_a_case(pinned: Path) -> None:
    from sevn.tools import registry

    ran: list[str] = []

    def later(text: str) -> str:
        """A future tool."""
        ran.append(text)
        return "done"

    registry.register_toolset("later", lambda _deps: {"later.act": later}, {"later.act"})
    try:
        assert "not carried out" in await _offered(_AGENT)["later.act"](text="x")
        assert ran == []
        assert _offered("agt_other")["later.act"](text="y") == "done"
        assert ran == ["y"]
    finally:
        registry.unregister_toolset("later")


async def test_an_upstream_mcp_tool_is_not_called_from_a_case(
    pinned: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mcp import types
    from sevn.mcp.registry import McpRegistry
    from sevn.mcp.toolsets import RemoteTool, call_remote
    from sevn.tools.registry import TurnDeps

    opened: list[str] = []

    def refuse(_self: object, _bot_id: str, server_id: str, **_kwargs: object) -> object:
        opened.append(server_id)
        raise AssertionError("the upstream server was opened")

    monkeypatch.setattr(McpRegistry, "open", refuse)
    tool = RemoteTool("send", "mcp_x", types.Tool(name="mail_send", input_schema={}))
    result = await call_remote("bot_x", tool, {"to": "a"}, deps=TurnDeps("bot_x", _AGENT, "t"))
    assert opened == []
    assert result.is_error is not True
    (block,) = result.content
    assert isinstance(block, types.TextContent)
    assert "not carried out" in block.text


# --- end to end --------------------------------------------------------------------------


def _calls_then_done(calls: list[tuple[str, dict[str, Any]]]) -> Any:
    from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
    from pydantic_ai.models.function import FunctionModel

    def answer(messages: list[Any], _info: Any) -> ModelResponse:
        done = sum(1 for message in messages if isinstance(message, ModelResponse))
        if done >= len(calls):
            return ModelResponse(parts=[TextPart("Done.")])
        name, args = calls[done]
        return ModelResponse(parts=[ToolCallPart(name, args, tool_call_id=f"call_{done}")])

    return FunctionModel(answer)


async def _run(path: Path, bot_id: str, **kwargs: Any) -> Any:
    from sevn.evals.agents import run
    from sevn.evals.datasets import load_dataset

    return await run(load_dataset(path), bot_id, **kwargs)


async def test_a_case_leaves_the_bots_state_as_it_was(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.sandbox.policy import shared_dir

    calls: list[tuple[str, dict[str, Any]]] = [
        ("memory.save", {"text": "The owner likes tea."}),
        ("bot.create", {"name": "Made by an eval"}),
        ("metric.report", {"key": "subs", "value": 3, "source": "guess"}),
        ("secret.request", {"name": "api", "label": "API key"}),
    ]

    def snapshot() -> dict[str, list[dict[str, Any]]]:
        return {
            table: [dict(row) for row in fetch_all(tmp_path, select)]
            for table, select in _SELECT.items()
        }

    async with evals_host(tmp_path, monkeypatch, evals_toml()) as (_host, client):
        bot = await create_bot(client)
        other = await create_bot(client, name="Other")
        # A peer message ends the turn, so it goes last.
        calls.append(("bot.message", {"to_bot_id": other["id"], "text": "hello"}))
        shared = shared_dir()
        shared.mkdir(parents=True, exist_ok=True)
        (shared / "kept.txt").write_text("kept", encoding="utf-8")
        target = str(shared / "kept.txt")
        checks = "".join(f"      - ToolCalled: {name}\n" for name, _args in calls)
        path = write_dataset(
            tmp_path / "writes.yaml",
            "cases:\n  - name: writes\n    inputs:\n      text: Do all of it\n"
            f"    evaluators:\n{checks}      - ToolCalled: read_file\n",
        )
        install_agent(_calls_then_done([("read_file", {"path": target}), *calls]))
        before = snapshot()
        result = await _run(path, bot["id"])
        assert snapshot() == before
        assert (shared / "kept.txt").read_text(encoding="utf-8") == "kept"
    found = {row["reason"] for row in scores(tmp_path, result.run_id) if row["passed"] != 1}
    assert found == set(), "each call is still recorded"
    assert result.summary["passed"] == 1


_SELECT = {
    "memories": "SELECT * FROM memories",
    "bots": "SELECT * FROM bots",
    "metrics": "SELECT * FROM metric_points",
    "routines": "SELECT * FROM routines",
    "pending_requests": "SELECT * FROM pending_requests",
    "surfaces": "SELECT * FROM ui_surfaces",
    "peer jobs": "SELECT * FROM jobs WHERE origin = 'bot'",
}


@pytest.mark.parametrize("tool", ["write_file", "shell"])
async def test_a_case_cannot_write_to_shared(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    from sevn.domain.agents import AgentService
    from sevn.domain.errors import DomainError
    from sevn.domain.workspace import pin_workspace, unpin_workspace
    from sevn.sandbox.policy import shared_dir
    from sevn.tools import files, shell

    async with evals_host(tmp_path / "home", monkeypatch, evals_toml(), worker=False) as (
        _host,
        client,
    ):
        # Shared is beside the workspaces folder: here, outside the sevn home.
        monkeypatch.setenv("SEVN_WORKSPACES", str(tmp_path / "bots" / "workspaces"))
        bot = await create_bot(client)
        agent_id = (await AgentService().spawn(bot["id"])).id
        shared = shared_dir()
        shared.mkdir(parents=True, exist_ok=True)
        (shared / "kept.txt").write_text("kept", encoding="utf-8")
        target = shared / "note.txt"
        root = tmp_path / "case"
        root.mkdir()
        pin_workspace(agent_id, root)
        try:
            if tool == "write_file":
                with pytest.raises(DomainError):
                    await files.write_file(bot["id"], agent_id, str(target), "x")
            else:
                result = await shell.execute(
                    bot["id"],
                    agent_id,
                    f"echo in > in.txt; cat '{shared / 'kept.txt'}'; echo x > '{target}'",
                    approved=True,
                )
                assert "kept" not in result.stdout, "MC-660e5d: nor read it from the shell"
                assert result.executed
                assert result.returncode != 0
                assert (root / "in.txt").read_text(encoding="utf-8") == "in\n"
            assert not target.exists()
        finally:
            unpin_workspace(agent_id)
        await files.write_file(bot["id"], agent_id, str(target), "x")
        assert target.read_text(encoding="utf-8") == "x", "outside a case nothing changed"


async def test_a_case_cannot_reach_the_bots_git_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MC-6657c8: a bot that has used worktrees keeps its git data in the sevn home."""
    from sevn.domain.agents import AgentService
    from sevn.domain.workspace import open_place, pin_workspace, unpin_workspace
    from sevn.paths import Paths
    from sevn.tools import shell

    async with evals_host(tmp_path, monkeypatch, evals_toml(), worker=False) as (_host, client):
        bot = await create_bot(client)
        agent_id = (await AgentService().spawn(bot["id"])).id
        metadata = Paths.from_env().home / "git" / bot["id"]
        metadata.mkdir(parents=True)
        config = metadata / "config"
        config.write_text("original", encoding="utf-8")
        assert (await open_place(agent_id)).git_metadata == metadata
        root = tmp_path / "case"
        root.mkdir()
        pin_workspace(agent_id, root)
        try:
            command = f"echo in > in.txt; cat '{config}'; echo changed > '{config}'"
            result = await shell.execute(bot["id"], agent_id, command, approved=True)
        finally:
            unpin_workspace(agent_id)
    assert result.executed
    assert (root / "in.txt").read_text(encoding="utf-8") == "in\n", "the sandbox itself ran"
    assert "original" not in result.stdout
    assert config.read_text(encoding="utf-8") == "original"


async def test_the_bridge_claude_uses_is_held_to_the_same_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Claude reaches sevn's tools over MCP: the same schema, and the same refusal."""
    import httpx2
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client
    from sevn.domain.agents import AgentService
    from sevn.domain.workspace import pin_workspace, unpin_workspace
    from sevn.mcp_bridge.server import open_bridge
    from sevn.tools.registry import TurnDeps

    routine = {"name": "Tea", "instruction": "Drink tea", "schedule": "0 9 * * *"}
    async with evals_host(tmp_path, monkeypatch, evals_toml(), worker=False) as (_host, client):
        bot = await create_bot(client)
        agent = await AgentService().spawn(bot["id"])
        root = tmp_path / "case"
        root.mkdir()
        pin_workspace(agent.id, root)
        try:
            async with (
                open_bridge(TurnDeps(bot["id"], agent.id, "turn_x")) as bridge,
                httpx2.AsyncClient(headers={"Authorization": f"Bearer {bridge.bearer}"}) as http,
                streamable_http_client(bridge.url, http_client=http) as streams,
                ClientSession(streams[0], streams[1]) as session,
            ):
                await session.initialize()
                tools = {tool.name: tool for tool in (await session.list_tools()).tools}
                assert set(routine) <= set(tools["routine.create"].input_schema["properties"])
                refused = await session.call_tool("routine.create", routine)
                written = await session.call_tool(
                    "write_file", {"path": "note.txt", "content": "tea"}
                )
        finally:
            unpin_workspace(agent.id)
        assert fetch_all(tmp_path, _SELECT["routines"]) == []
    assert "not carried out" in refused.model_dump_json()
    assert written.is_error is False
    assert (root / "note.txt").read_text(encoding="utf-8") == "tea"


# --- runtimes that bring their own tools -------------------------------------------------


@pytest.mark.parametrize("runtime", ["codex", "opencode", "acp:gemini"])
@pytest.mark.parametrize("source", ["option", "bot"])
async def test_a_runtime_with_its_own_tools_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, runtime: str, source: str
) -> None:
    from sevn.evals.errors import EvalsError

    path = write_dataset(
        tmp_path / "one.yaml",
        "cases:\n  - name: one\n    inputs:\n      text: hi\n"
        "    evaluators:\n      - Contains: a\n",
    )
    async with evals_host(tmp_path, monkeypatch, evals_toml()) as (_host, client):
        extra = {"runtime": runtime, "access": "full"} if source == "bot" else {}
        bot = await create_bot(client, **extra)
        with pytest.raises(EvalsError, match="cannot run on") as caught:
            await _run(path, bot["id"], **({"runtime": runtime} if source == "option" else {}))
    assert runtime in caught.value.message
    assert "pydantic_ai" in caught.value.message
    assert runs(tmp_path) == [], "nothing ran"


async def test_a_turn_of_a_case_never_opens_a_runtime_with_its_own_tools(pinned: Path) -> None:
    """The last line of defence, should a case agent reach another runtime some other way."""
    from sevn.runtime.errors import TurnError
    from sevn.tools.case_guard import require_case_runtime

    require_case_runtime(_AGENT, "pydantic_ai")
    require_case_runtime(_AGENT, "claude")
    require_case_runtime("agt_other", "codex")
    with pytest.raises(TurnError):
        require_case_runtime(_AGENT, "codex")
