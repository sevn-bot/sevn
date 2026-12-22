"""Browser RED-suite helpers (plan 0060 W1). Product imports stay inside calls."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest

from support.botcore import arm_configured, upgrade_home
from support.repo import repo_root

PAGES = repo_root() / "host" / "tests" / "fixtures" / "pages"
REF = re.compile(r"\[ref=(e\d+)\]")


def browser_toml(chrome: Path, *, transport: str = "pipe", extra: str = "") -> str:
    """config.toml for a disposable home whose browser is the test Chromium, headless."""
    return (
        '[secrets]\nbackend = "age-file"\n\n'
        f"[browser]\nchrome_path = {str(chrome)!r}\nheadless = true\n"
        f'transport = "{transport}"\n' + extra
    )


async def browser_bot(
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    chrome: Path,
    *,
    approval_policy: str = "ask",
    transport: str = "pipe",
) -> tuple[Any, Any]:
    """A configured home with one bot (browser on) and one agent."""
    from sevn.domain.agents import AgentService
    from sevn.domain.bots import BotService

    arm_configured(monkeypatch, home, browser_toml(chrome, transport=transport))
    await upgrade_home(home)
    bot = await BotService().create("Browser fixture", approval_policy=approval_policy)
    agent = await AgentService().spawn(bot.id)
    return bot, agent


def browser_tools(bot_id: str, agent_id: str, *, approved: bool = False) -> dict[str, Any]:
    """The registered browser toolset for one turn, as the runtime builds it (K-REG)."""
    from sevn.browser.tools import browser_toolset
    from sevn.tools.registry import TurnDeps

    made = browser_toolset(TurnDeps(bot_id=bot_id, agent_id=agent_id, approved=approved))
    assert isinstance(made, dict)
    return made


def ref_for(snapshot: str, role: str, name: str) -> str:
    """The ``eN`` ref on the snapshot line naming ``role "name"``."""
    for line in snapshot.splitlines():
        if role in line and f'"{name}' in line:
            found = REF.search(line)
            if found is not None:
                return found.group(1)
    raise AssertionError(f'no ref for {role} "{name}" in snapshot:\n{snapshot[:2000]}')


async def seed_secret(owner_id: str, name: str, value: str, *, scope: str = "bot") -> str:
    """Store ``value`` as a scoped secret and return its ``secret://`` handle."""
    import asyncio

    from sevn.domain.ids import new_id
    from sevn.domain.session import open_session
    from sevn.secrets.refs import backend, handle, scoped_key
    from sevn.store.models import SecretRef

    key = scoped_key(scope, owner_id, name)
    store = await asyncio.to_thread(backend)
    await asyncio.to_thread(store.set, key, value)
    async with open_session() as session:
        session.add(
            SecretRef(
                id=new_id("sref_"),
                name=name,
                scope=scope,
                owner_id=owner_id,
                kind="password",
                store_key=key,
                created_by=None,
                used_by=[],
                last_used_at=None,
            )
        )
        await session.commit()
    return handle(scope, name)  # type: ignore[arg-type]
