"""User mentions and replies route through durable channel history."""

from pathlib import Path

import pytest
from support.chat import connected, load_modules, mint_id, ok, request


@pytest.mark.xfail(strict=False, reason="green after W5")
async def test_post_routes_to_mentioned_member_and_replays_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    load_modules("sevn.http")

    async with connected(tmp_path, monkeypatch) as (_, client):
        bots = []
        for name in ("Lead", "Writer"):
            response, _ = await request(
                client, "bots.create", {"name": name, "op_id": mint_id("op_")}
            )
            bots.append(ok(response)["id"])
        created, _ = await request(
            client,
            "channels.create",
            {
                "name": "Drafts",
                "purpose": "Write together",
                "lead_bot_id": bots[0],
                "member_bot_ids": bots,
                "op_id": mint_id("op_"),
            },
        )
        channel_id = ok(created)["id"]
        params = {
            "channel_id": channel_id,
            "text": "@Writer draft the introduction",
            "op_id": mint_id("op_"),
        }
        first, _ = await request(client, "channels.post", params)
        retry, _ = await request(client, "channels.post", params)
        assert ok(first) == ok(retry)
        history, _ = await request(client, "channels.history", {"channel_id": channel_id})
        messages = ok(history)["messages"]
        assert len([message for message in messages if message["text"] == params["text"]]) == 1
        assert bots[1] in ok(first)["bot_ids"]
