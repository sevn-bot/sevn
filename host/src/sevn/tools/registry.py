"""``register_toolset`` so later plans add tools without editing core (D19)."""

from __future__ import annotations

import importlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import cast

from sevn.domain.bots import BotRecord
from sevn.tools.case_guard import case_tools, in_case


@dataclass(frozen=True, slots=True)
class TurnDeps:
    """Identifiers a toolset factory closes over for one turn."""

    bot_id: str = ""
    agent_id: str = ""
    turn_id: str = ""
    approved: bool = False
    routine_silence: bool = False


type ToolsetFactory = Callable[[TurnDeps], object]
type ToolsetCondition = Callable[[BotRecord], bool]


@dataclass(frozen=True, slots=True)
class RegisteredToolset:
    """One registered toolset and the bot predicate that includes it."""

    name: str
    factory: ToolsetFactory
    eager: set[str]
    condition: ToolsetCondition
    deferred: set[str]
    contextual: set[str]
    requires_approval: set[str]
    resumed: ToolsetFactory | None = None


def always(_bot: BotRecord) -> bool:
    """Include the toolset for every bot."""
    return True


_toolsets: dict[str, RegisteredToolset] = {}


def register_toolset(
    name: str,
    factory: ToolsetFactory,
    eager: set[str],
    condition: ToolsetCondition = always,
    *,
    deferred: set[str] | None = None,
    contextual: set[str] | None = None,
    resumed: ToolsetFactory | None = None,
    requires_approval: set[str] | None = None,
) -> None:
    """Register ``factory``. A second registration of ``name`` replaces the first.

    ``factory`` may offer fewer tools by the time an approval resumes its turn. ``resumed``
    builds every tool of the set, so an answered call still runs; the runtime takes only the
    answered tools from it and never shows them to the model.

    Every toolset is guarded: for an eval case only the tools ``case_guard`` lists run.
    """
    _toolsets[name] = RegisteredToolset(
        name=name,
        factory=_guarded(factory),
        eager=set(eager),
        condition=condition,
        deferred=set() if deferred is None else set(deferred),
        contextual=set() if contextual is None else set(contextual),
        resumed=None if resumed is None else _guarded(resumed),
        requires_approval=set() if requires_approval is None else set(requires_approval),
    )


def _guarded(factory: ToolsetFactory) -> ToolsetFactory:
    def build(deps: TurnDeps) -> object:
        offered = factory(deps)
        return case_tools(offered) if in_case(deps.agent_id) else offered

    return build


def unregister_toolset(name: str) -> None:
    """Remove one toolset. Missing names are ignored."""
    _toolsets.pop(name, None)


def toolsets_for(bot: BotRecord) -> list[RegisteredToolset]:
    """Toolsets whose condition accepts ``bot``, in registration order."""
    return [item for item in _toolsets.values() if item.condition(bot)]


def tool_functions(value: object) -> list[tuple[str, Callable[..., object]]]:
    """Names and callables from a toolset factory result."""
    if not isinstance(value, dict):
        return []
    found: list[tuple[str, Callable[..., object]]] = []
    mapping = cast("Mapping[object, object]", value)
    for key, item in mapping.items():
        if isinstance(key, str) and callable(item):
            found.append((key, item))
    return found


def register_feature_tools() -> None:
    """Import tool modules so ``register_toolset`` runs before a turn."""
    for module in (
        "sevn.tools.files",
        "sevn.tools.user",
        "sevn.tools.agents",
        "sevn.tools.history",
        "sevn.tools.shell",
        "sevn.routines.tools",
        "sevn.tools.metric",
        "sevn.tools.system",
        "sevn.tools.genui",
        "sevn.tools.secrets",
        "sevn.skills.tools",
        "sevn.browser.tools",
        "sevn.tools.bots",
        "sevn.tools.delegate",
        "sevn.tools.genui",
        "sevn.tools.secrets",
        "sevn.devices.tools",
    ):
        importlib.import_module(module)
    from sevn.tools.shell import shell_toolset

    register_toolset("shell", shell_toolset, set(), deferred={"shell"})
