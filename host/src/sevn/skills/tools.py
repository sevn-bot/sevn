"""Caller-bound skills operations for runtime toolsets."""

from __future__ import annotations

from sevn.domain.bots import BotService
from sevn.skills.library import SkillLibrary
from sevn.tools.registry import TurnDeps, register_toolset


async def list_bot_skills(bot_id: str) -> list[dict[str, object]]:
    bot = await BotService().get(bot_id)
    return [
        {
            "id": f"skill:{entry.spec.name}",
            "name": entry.spec.name,
            "description": entry.spec.description,
            "source": entry.source,
            "revision": entry.revision,
            "enabled": entry.enabled,
            "problem": entry.problem,
        }
        for entry in await SkillLibrary().entries(bot)
    ]


def _skill_tools(deps: TurnDeps) -> dict[str, object]:
    library = SkillLibrary()

    async def list_skills() -> list[dict[str, object]]:
        """List available skills, including their status and source."""
        return await list_bot_skills(deps.bot_id)

    async def create(
        name: str, description: str, body: str, files: dict[str, str] | None = None
    ) -> dict[str, str]:
        """Create a named skill and its first immutable revision."""
        result = await library.create(name, description, body, files=files)
        return {"name": result.name, "revision": result.revision, "sha256": result.sha256}

    async def revise(
        name: str,
        expected_revision: str,
        body: str,
        description: str | None = None,
        files: dict[str, str] | None = None,
    ) -> dict[str, str]:
        """Create a new revision if the prior revision still matches."""
        result = await library.revise(
            name,
            expected_revision=expected_revision,
            body=body,
            description=description,
            files=files,
        )
        return {"name": result.name, "revision": result.revision, "sha256": result.sha256}

    async def enable(name: str, on: bool, pinned_revision: str | None = None) -> str:
        """Enable or disable a skill for this bot, with an optional pinned revision."""
        await library.enable(deps.bot_id, name, on, pinned_revision=pinned_revision)
        return "enabled" if on else "disabled"

    async def read_file(name: str, path: str) -> str:
        """Read a relative resource file from an enabled skill."""
        bot = await BotService().get(deps.bot_id)
        return await library.read_file(bot, name, path)

    return {
        "skill.list": list_skills,
        "skill.create": create,
        "skill.revise": revise,
        "skill.enable": enable,
        "skill.read_file": read_file,
    }


register_toolset(
    "skills",
    _skill_tools,
    {"skill.list"},
    deferred={"skill.create", "skill.revise", "skill.enable", "skill.read_file"},
)
