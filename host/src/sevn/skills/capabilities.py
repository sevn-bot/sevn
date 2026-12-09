"""Translate sevn skill names into the native deferred capability catalog."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from pydantic_ai import Tool
from pydantic_ai.capabilities import Capability

from sevn.domain.bots import BotRecord
from sevn.skills.library import SkillLibrary


def native_skill_id(name: str) -> str:
    """The SDK reserves colons in capability IDs. The sevn ID is skill:<name>."""
    return f"skill-{name}"


def _reader(library: SkillLibrary, bot: BotRecord, name: str) -> Callable[[str], Awaitable[str]]:
    async def read_reference(path: str) -> str:
        """Read a reference, script, or asset from this enabled skill."""
        return await library.read_file(bot, name, path)

    return read_reference


async def skill_capabilities(bot: BotRecord) -> list[Capability[None]]:
    library = SkillLibrary()
    return [
        Capability(
            id=native_skill_id(entry.spec.name),
            description=entry.spec.description,
            instructions=entry.spec.body,
            defer_loading=True,
            tools=[
                Tool(
                    _reader(library, bot, entry.spec.name),
                    name=f"skill_read_{entry.spec.name.replace('-', '_')}",
                    takes_ctx=False,
                )
            ],
        )
        for entry in await library.entries(bot)
        if entry.enabled and entry.problem is None
    ]
