"""A completed model request publishes the current context measurement."""

from pathlib import Path

import pytest
from fakes.models import function_model
from support.chat import connected, fetch_all, load_modules, mint_id, ok, poll_rows, request


async def test_context_after_model_request(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import json

    from sevn.runtime.models import use_model
    from sevn.runtime.worker import bind

    load_modules("sevn.http")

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


async def test_history_returns_only_this_lane_and_redacts_action_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.runtime.activity import context_sample, record_action
    from sevn.runtime.events import RuntimeEvent
    from support.canary import canary

    load_modules("sevn.http")

    async with connected(tmp_path, monkeypatch) as (host, client):
        with canary() as probe:
            start = RuntimeEvent(
                kind="tool_call_started", name="shell", args={"command": "pwd"}, request_id="call"
            )
            end = RuntimeEvent(
                kind="tool_call_finished",
                name="shell",
                text="exit code: 0\n" + probe.value,
                request_id="call",
            )
            await record_action(host.hub, "b", "a", "t1", end, start)
            await record_action(host.hub, "b", "other", "t2", end, start)
            await record_action(host.hub, "elsewhere", "a", "t3", end, start)
            await context_sample(host.hub, "b", "a", "t1", 100, 500, True)
            await context_sample(host.hub, "b", "a", "t1", 103, 500, False)
            result, _ = await request(client, "history.read", {"bot_id": "b", "agent_id": "a"})
            body = ok(result)
            assert len(body["actions"]) == 1
            row = body["actions"][0]
            assert (row["turn_id"], row["kind"], row["name"], row["exit_code"]) == (
                "t1",
                "command",
                "pwd",
                0,
            )
            assert probe.value not in row["output"] and "redacted" in row["output"]
            assert body["context"] == {
                "agent_id": "a",
                "turn_id": "t1",
                "used_tokens": 103,
                "window_tokens": 500,
                "compactions": ["t1"],
            }
            probe.assert_absent(probe.value)
