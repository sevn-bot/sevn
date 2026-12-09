"""A completed model request publishes the current context measurement."""

from pathlib import Path

import pytest
from fakes.models import function_model
from support.chat import connected, fetch_all, mint_id, ok, poll_rows, request


@pytest.mark.xfail(strict=False, reason="green after W3")
async def test_context_after_model_request(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import json

    import sevn.http  # noqa: F401
    from sevn.runtime.models import use_model
    from sevn.runtime.worker import bind

    use_model(function_model([{"kind": "text", "text": "done"}]))
    async with connected(tmp_path, monkeypatch) as (host, client):
        bind(host.hub)
        frame, _ = await request(
            client, "bots.create", {"name": "Context", "op_id": mint_id("op_")}
        )
        sent, _ = await request(
            client,
            "messages.send",
            {"bot_id": ok(frame)["id"], "text": "hello", "op_id": mint_id("op_")},
        )
        job = ok(sent)
        await poll_rows(
            tmp_path,
            "SELECT status FROM jobs WHERE id=?",
            (str(job["job_id"]),),
            lambda rows: bool(rows) and rows[0]["status"] == "done",
        )
        rows = fetch_all(tmp_path, "SELECT payload FROM events WHERE type='turn.context'")
        assert rows, "turn.context missing after model request"
        event = json.loads(rows[0]["payload"])
        assert event["agent_id"] == job["agent_id"]
        assert event["turn_id"] and isinstance(event["compactions"], list)
        assert event["window_tokens"] is None
        assert event["used_tokens"] is None or event["used_tokens"] > 0
