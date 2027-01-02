from __future__ import annotations

import asyncio
import secrets
from pathlib import Path

from support.canary import canary
from support.chat import connected, fetch_all, mint_id, ok, poll_rows, request
from support.genui import (
    assert_absent,
    pending_secret,
    scripted_turn,
    secret_call,
    start_turn,
    submit,
)


async def test_tool_output_redacted_before_model(tmp_path, monkeypatch):
    value = secrets.token_urlsafe(24)
    async with connected(tmp_path, monkeypatch) as (host, client):
        with canary() as capture, scripted_turn(secret_call()):
            bot_id, job_id = await start_turn(host, client)
            request_id = await pending_secret(tmp_path)
            receipt = ok(await submit(client, request_id, value))
            await poll_rows(
                tmp_path,
                "SELECT status FROM jobs WHERE id=?",
                (job_id,),
                lambda rows: rows[0]["status"] == "done",
            )
            [row] = fetch_all(tmp_path, "SELECT workspace_path FROM bots WHERE id=?", (bot_id,))
            file = Path(row["workspace_path"], "fixture.txt")
            await asyncio.to_thread(file.write_text, f"fixture {value}", encoding="utf-8")
            with scripted_turn(("read_file", {"path": "fixture.txt"})) as results:
                next_job = ok(
                    (
                        await request(
                            client,
                            "messages.send",
                            {
                                "bot_id": bot_id,
                                "text": "Read fixture",
                                "op_id": mint_id("op_"),
                            },
                        )
                    )[0]
                )["job_id"]
                await poll_rows(
                    tmp_path,
                    "SELECT status FROM jobs WHERE id=?",
                    (next_job,),
                    lambda rows: rows[0]["status"] == "done",
                )
            returned = [result.content for result in results if result.tool_name == "read_file"]
            assert returned and "fixture" in str(returned)
            capture.assert_absent(value)
        assert_absent(value, receipt, results)


async def test_env_injection_at_spawn(tmp_path, monkeypatch):
    import hashlib
    import json
    import sys

    from sevn.domain.agents import AgentService
    from sevn.domain.bots import BotService
    from sevn.runtime.base import TurnContext
    from sevn.runtime.runtimes.acp import AcpRuntime
    from support.repo import repo_root

    value = secrets.token_urlsafe(24)
    expected = hashlib.sha256(value.encode()).hexdigest()
    marker = tmp_path / "env-injected"
    fake = repo_root() / "host/tests/fakes/fake_acp_agent.py"
    wrapper = tmp_path / "probe_env.py"
    wrapper.write_text(
        "import hashlib, os, sys\n"
        "from pathlib import Path\n"
        "digest = hashlib.sha256(os.environ['OPENCODE_API_KEY'].encode()).hexdigest()\n"
        "assert digest == sys.argv[1]\n"
        "Path(sys.argv[2]).touch()\n"
        "os.execv(sys.executable, [sys.executable, *sys.argv[3:]])\n",
        encoding="utf-8",
    )
    monkeypatch.setenv(
        "SEVN_RUNTIMES__OPENCODE__ENV",
        json.dumps(
            {
                "OPENCODE_API_KEY": "secret://host/demo-key",
            }
        ),
    )
    async with connected(tmp_path, monkeypatch) as (host, client):
        with canary() as capture, scripted_turn(secret_call()):
            _, job_id = await start_turn(host, client)
            request_id = await pending_secret(tmp_path)
            receipt = ok(await submit(client, request_id, value))
            await poll_rows(
                tmp_path,
                "SELECT status FROM jobs WHERE id=?",
                (job_id,),
                lambda rows: rows[0]["status"] == "done",
            )
            bot = await BotService().create("Fixture for ACP", runtime="opencode", access="full")
            ok(
                (
                    await request(
                        client,
                        "bots.update",
                        {"bot_id": bot.id, "network": "on", "op_id": mint_id("op_")},
                    )
                )[0]
            )
            agent = await AgentService().spawn(bot.id)
            runtime = AcpRuntime(
                hub=host.hub,
                command=(
                    sys.executable,
                    str(wrapper),
                    expected,
                    str(marker),
                    str(fake),
                    str(tmp_path / "fake-acp.jsonl"),
                ),
            )
            try:
                await runtime.open(agent)
                turn = TurnContext(agent=agent, bot=bot, text="fixture", turn_id=mint_id("turn_"))
                async with asyncio.timeout(10):
                    events = [event async for event in runtime.run_turn(turn)]
                assert events[-1].kind == "turn_finished"
                assert marker.is_file()
            finally:
                await runtime.close(agent.id)
            capture.assert_absent(value)
        assert_absent(value, receipt, events)
