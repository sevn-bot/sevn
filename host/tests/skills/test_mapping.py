"""Skill progressive disclosure and copy lifecycle with file ownership checks."""

import hashlib
import json
from pathlib import Path

import pytest
from support.canary import model_request_payloads
from support.chat import connected

pytestmark = pytest.mark.xfail(reason="green after W5", strict=False)
SKILL_NAME = "w1-skill"
SKILL_BODY = "Distinct fixture directions shown only after loading."


async def _enabled():
    from sevn.domain.bots import BotService
    from sevn.skills.library import SkillLibrary

    bot = await BotService().create("Skill fixture")
    library = SkillLibrary()
    await library.create(SKILL_NAME, "A distinctive fixture", SKILL_BODY)
    await library.enable(bot.id, SKILL_NAME, True)
    return bot, library


@pytest.mark.parametrize("load", [False, True], ids=["catalog_only", "load_body"])
async def test_pydantic_ai_gets_deferred_capability_per_skill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, load: bool
) -> None:
    from fakes.models import function_model
    from sevn.domain.agents import AgentService
    from sevn.runtime.base import TurnContext
    from sevn.runtime.runtimes.pydantic_ai import PydanticAIRuntime
    from sevn.skills.tools import list_bot_skills

    async with connected(tmp_path, monkeypatch):
        bot, _ = await _enabled()
        listed = await list_bot_skills(bot.id)
        assert any(row["id"] == f"skill:{SKILL_NAME}" for row in listed)
        agent = await AgentService().spawn(bot.id)
        name = f"w1-skill-{load}"
        steps = [[{"kind": "text", "text": "finished"}]]
        if load:
            steps.insert(
                0,
                [
                    {
                        "kind": "tool",
                        "name": "load_capability",
                        "args": {"id": f"skill-{SKILL_NAME}"},
                    }
                ],
            )
        runtime = PydanticAIRuntime(model=function_model(steps, model_name=name))
        ctx = TurnContext(agent=agent, bot=bot, text="Use the fixture")
        assert "turn_finished" in [event.kind async for event in runtime.run_turn(ctx)]
        requests = [item for item in model_request_payloads() if item["model_name"] == name]
        first = repr(requests[0])
        assert f"skill-{SKILL_NAME}" in first and "A distinctive fixture" in first
        assert SKILL_BODY not in first
        assert (SKILL_BODY in repr(requests[1:])) is load


@pytest.mark.parametrize(("runtime", "cli_folder"), [("claude", ".claude"), ("codex", ".agents")])
async def test_cli_copies_and_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, runtime: str, cli_folder: str
) -> None:
    from sevn.skills.install import install_skills

    async with connected(tmp_path, monkeypatch):
        bot, _ = await _enabled()
        await install_skills(bot, runtime)
        workspace = Path(bot.workspace_path)
        copied = workspace / cli_folder / "skills" / SKILL_NAME / "SKILL.md"
        assert SKILL_BODY in copied.read_text()
        lock = json.loads((workspace / ".sevn/skills.lock").read_text())
        assert lock[SKILL_NAME]["revision"]
        assert (
            lock[SKILL_NAME]["files"]["SKILL.md"] == hashlib.sha256(copied.read_bytes()).hexdigest()
        )


async def test_disable_moves_to_off_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from sevn.skills.install import install_skills

    async with connected(tmp_path, monkeypatch):
        bot, library = await _enabled()
        await install_skills(bot, "codex")
        workspace = Path(bot.workspace_path)
        original = workspace / ".agents/skills" / SKILL_NAME / "SKILL.md"
        before = original.read_bytes()
        await library.enable(bot.id, SKILL_NAME, False)
        await install_skills(bot, "codex")
        assert not original.exists()
        assert (workspace / ".sevn/skills.off" / SKILL_NAME / "SKILL.md").read_bytes() == before


async def test_modified_copy_not_overwritten(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from sevn.skills.install import install_skills

    async with connected(tmp_path, monkeypatch):
        bot, _ = await _enabled()
        await install_skills(bot, "codex")
        copied = Path(bot.workspace_path) / ".agents/skills" / SKILL_NAME / "SKILL.md"
        copied.write_text("User's local edit")
        findings = await install_skills(bot, "codex")
        assert copied.read_text() == "User's local edit"
        assert any(item.problem == "locally modified" for item in findings)
