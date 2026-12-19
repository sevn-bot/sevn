"""What an offline eval case may do (plan 0095).

A case runs the bot's real profile, so its model sees the bot's real tools. Only the tools
in ``CASE_TOOLS`` run. They read, or they write inside the case folder. Every other tool is
offered unchanged and its call is recorded, so ``ToolCalled`` still works, but the call is
answered here instead of being carried out. A tool added later is not on the list, so it
does not run either until someone has checked it.

A runtime that brings its own tools cannot be held to this list, so it runs no case.
"""

from __future__ import annotations

import functools
from collections.abc import Callable, Mapping
from typing import cast

from sevn.domain.workspace import pinned_root

# The file tools and ``shell`` check the case folder themselves: neither writes to Shared.
# ``delegate`` builds its sub-agent's tools from the same, guarded toolsets.
CASE_TOOLS = frozenset(
    {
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
)

# Pydantic AI and Claude get their tools from the toolset registry only. Codex and ACP
# agents also have their own shell, file tools and MCP servers.
CASE_RUNTIMES = ("pydantic_ai", "claude")


def in_case(agent_id: str) -> bool:
    """Whether this agent is running an offline eval case in this process."""
    return pinned_root(agent_id) is not None


def not_run(name: str) -> str:
    """What the model reads instead of the result of a tool that did not run."""
    return f"This is a test run. The call to {name} was recorded but not carried out."


def case_tools(offered: object) -> dict[str, object]:
    """``offered`` by a toolset, with every tool outside ``CASE_TOOLS`` replaced."""
    if not isinstance(offered, dict):
        return {}
    tools = cast("Mapping[str, object]", offered)
    return {
        name: _recorded_only(name, tool) if callable(tool) and name not in CASE_TOOLS else tool
        for name, tool in tools.items()
    }


def _recorded_only(name: str, tool: Callable[..., object]) -> Callable[..., object]:
    # ``wraps`` keeps the signature and docstring the model's tool schema is built from.
    @functools.wraps(tool)
    async def recorded(*_args: object, **_kwargs: object) -> str:
        return not_run(name)

    return recorded


def require_case_runtime(agent_id: str, runtime: str) -> None:
    """Refuse to open a runtime with its own tools for an eval case."""
    from sevn.runtime.errors import TurnError

    if in_case(agent_id) and runtime not in CASE_RUNTIMES:
        raise TurnError(f"an eval case cannot run on {runtime}")
