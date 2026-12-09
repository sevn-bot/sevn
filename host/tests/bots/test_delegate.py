"""Delegate runs one restricted sub-agent with a shared usage budget."""

from pathlib import Path
from types import SimpleNamespace

import pytest
from support.chat import connected, mint_id

pytestmark = pytest.mark.xfail(reason="green after W6", strict=False)


async def test_delegate_restricted_toolset_and_shared_usage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from pydantic_ai.messages import ModelResponse, TextPart
    from pydantic_ai.models.function import FunctionModel
    from pydantic_ai.usage import RunUsage
    from sevn.domain.agents import AgentService
    from sevn.domain.bots import BotService
    from sevn.runtime.models import use_model
    from sevn.tools.delegate import delegate
    from sevn.tools.registry import TurnDeps

    found: list[str] = []

    async def reply(_messages: list, info: object) -> ModelResponse:
        found.extend(tool.name for tool in info.function_tools)
        return ModelResponse(parts=[TextPart(content="delegate fixture")])

    model = FunctionModel(reply)
    async with connected(tmp_path, monkeypatch):
        bot = await BotService().create("Delegate owner", access="workspace")
        agent = await AgentService().spawn(bot.id)
        usage = RunUsage()
        ctx = SimpleNamespace(
            deps=TurnDeps(bot_id=bot.id, agent_id=agent.id, turn_id=mint_id("turn_")),
            usage=usage,
            model=model,
        )
        use_model(model)
        try:
            assert "delegate fixture" in await delegate(ctx, "Research timing", kind="research")
            assert usage.requests == 1
            assert "read_file" in found
            assert not any(
                name == "delegate" or name == "shell" or name.startswith("bot.") for name in found
            )
        finally:
            use_model(None)


async def test_delegate_depth_1(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from sevn.domain.errors import DomainError
    from sevn.tools.delegate import delegate, delegate_depth

    async with connected(tmp_path, monkeypatch):
        token = delegate_depth.set(1)
        try:
            with pytest.raises(DomainError, match="depth") as caught:
                await delegate(SimpleNamespace(), "Nested attempt", kind="general")
            assert caught.value.code == "delegate_depth"
        finally:
            delegate_depth.reset(token)
