"""A channel's prompt has a bounded tail and a persisted summary revision."""

import sqlite3
from pathlib import Path

import pytest
from support.chat import connected, load_modules, mint_id, ok, request

pytestmark = pytest.mark.xfail(strict=False, reason="green after W5")


async def test_migrations_single_head_with_channel_tables(tmp_path: Path) -> None:
    from sevn.store.db import upgrade

    db_path = tmp_path / "sevn.db"
    await upgrade(f"sqlite+aiosqlite:///{db_path}")
    with sqlite3.connect(db_path) as db:
        assert len(db.execute("SELECT version_num FROM alembic_version").fetchall()) == 1
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"channels", "channel_members", "channel_summaries", "channel_messages"} <= tables


async def test_channel_history_pages_without_duplicates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    load_modules("sevn.http")

    async with connected(tmp_path, monkeypatch) as (_, client):
        bot, _ = await request(client, "bots.create", {"name": "Lead", "op_id": mint_id("op_")})
        bid = ok(bot)["id"]
        result, _ = await request(
            client,
            "channels.create",
            {
                "name": "Test",
                "purpose": "Coordinate",
                "lead_bot_id": bid,
                "member_bot_ids": [bid],
                "op_id": mint_id("op_"),
            },
        )
        cid = ok(result)["id"]
        for n in range(25):
            sent, _ = await request(
                client,
                "channels.post",
                {"channel_id": cid, "text": f"note {n}", "op_id": mint_id("op_")},
            )
            ok(sent)
        first, _ = await request(client, "channels.history", {"channel_id": cid, "limit": 20})
        recent = ok(first)["messages"]
        assert len(recent) == 20
        previous, _ = await request(
            client,
            "channels.history",
            {"channel_id": cid, "before": min(item["seq"] for item in recent), "limit": 20},
        )
        assert len({item["seq"] for item in recent + ok(previous)["messages"]}) == 25
