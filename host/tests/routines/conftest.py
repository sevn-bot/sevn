"""Small RPC fixture for the routines and scheduling suites."""

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from support.chat import connected, load_modules
from support.routines import call


@pytest.fixture
async def routines_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple]:
    load_modules("sevn.api.bots", "sevn.api.routines", "sevn.api.messages", "sevn.api.agents")
    async with connected(tmp_path, monkeypatch) as (host, client):
        bot_id = (await call(client, "bots.create", name="Routine Test"))["id"]
        yield host, client, bot_id
