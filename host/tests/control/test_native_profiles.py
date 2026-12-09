"""Restrict native adapter starts and re-entry before a provider is contacted."""

import pytest
from support.memory import memory_host


@pytest.mark.parametrize("runtime", ["claude", "codex", "opencode", "acp:cursor"])
async def test_restricted_profile_blocks_native_start(tmp_path, monkeypatch, runtime):
    from fakes.fake_claude import FakeClaudeClient
    from sevn.domain.agents import AgentService
    from sevn.domain.bots import BotService
    from sevn.runtime.errors import TurnError
    from sevn.runtime.runtimes.acp import AcpRuntime
    from sevn.runtime.runtimes.claude import ClaudeRuntime
    from sevn.runtime.runtimes.codex import CodexRuntime

    monkeypatch.setenv("SEVN_WORKSPACES", str(tmp_path / "workspaces"))
    async with memory_host(
        tmp_path, monkeypatch, config_extra='\n[host.control]\nlevel="standard"\n'
    ) as host:
        bot = await BotService().create("Native lane", runtime=runtime, access="full")
        agent = await AgentService().spawn(bot.id)
        monkeypatch.setenv("SEVN_HOST__CONTROL__LEVEL", "restricted")
        if runtime == "claude":
            adapter = ClaudeRuntime(FakeClaudeClient(), hub=host.hub)
        elif runtime == "codex":
            adapter = CodexRuntime(hub=host.hub, command=("unused-test-command",))
        else:
            adapter = AcpRuntime(hub=host.hub, command=("unused-test-command",))
        with pytest.raises(TurnError, match="unavailable under the restricted host profile"):
            await adapter.open(agent)
