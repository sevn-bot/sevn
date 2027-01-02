"""Browser and computer tools stay blocked inside an offline eval case (plan 0060 W5/0095)."""

from __future__ import annotations

from pathlib import Path

import pytest
from support.computer import computer_bot
from support.cua import fake_driver


async def test_browser_tools_are_recorded_but_never_run_in_a_case(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.domain.workspace import pin_workspace, unpin_workspace
    from sevn.tools import registry

    agent_id = "agt_browser_case"
    root = tmp_path / "case"
    root.mkdir()
    pin_workspace(agent_id, root)
    try:
        registry.register_feature_tools()
        entry = next(item for item in registry._toolsets.values() if item.name == "browser")
        deps = registry.TurnDeps(bot_id="bot_x", agent_id=agent_id, turn_id="turn_x")
        offered = dict(registry.tool_functions(entry.factory(deps)))
        assert offered
        for name in ("browser.open", "browser.evaluate", "browser.fill_secret"):
            result = await offered[name](url="https://example.test")
            assert "not carried out" in result, name
        outside = dict(
            registry.tool_functions(
                entry.factory(
                    registry.TurnDeps(bot_id="bot_x", agent_id="agt_other", turn_id="turn_x")
                )
            )
        )
        assert outside["browser.open"].__name__ != "recorded"
    finally:
        unpin_workspace(agent_id)


async def test_computer_tools_are_absent_and_refused_in_a_case(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.computer.errors import ComputerError
    from sevn.computer.gateway import close_computer, run_action
    from sevn.computer.toolset import prepare
    from sevn.domain.workspace import pin_workspace, unpin_workspace

    driver = fake_driver(tmp_path / "driver")
    root = tmp_path / "case"
    root.mkdir()
    try:
        bot, agent = await computer_bot(tmp_path / "home", monkeypatch, driver)
        pin_workspace(agent.id, root)
        try:
            prepared = await prepare(bot, agent.id)
            assert prepared.tools == {}
            with pytest.raises(ComputerError) as excinfo:
                await run_action(bot.id, agent.id, "list_windows", {})
            assert excinfo.value.code == "disabled"
            assert "not carried out" in excinfo.value.message
            assert driver.calls() == []
        finally:
            unpin_workspace(agent.id)
        outside = await prepare(bot, agent.id)
        assert "list_windows" in outside.tools
    finally:
        await close_computer()
        driver.cleanup()
