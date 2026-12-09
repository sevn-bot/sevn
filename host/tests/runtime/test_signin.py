"""An owner can see a CLI challenge without persisting or publishing its code."""

from __future__ import annotations

import asyncio
import secrets
from uuid import uuid4

import pytest
from sevn.runtime.installs import Resolved
from sevn.secrets.registry import register
from support.chat import connected, drain, fetch_all, mint_id, ok, request
from support.genui import assert_absent, caps_session


async def test_device_signin_keeps_the_code_out_of_history(tmp_path, monkeypatch):
    first = secrets.token_hex(3).upper()
    second = secrets.token_hex(3).upper()
    code = f"{first}-{second}"
    fake = tmp_path / "fake-device-cli"
    fake.write_text(
        "#!/bin/sh\n"
        "[ \"$*\" = 'login --device-auth' ] || exit 1\n"
        f"printf '\\nhttps://auth.openai.com/codex/device\\n{code}\\n'\n",
        encoding="utf-8",
    )
    fake.chmod(0o700)
    monkeypatch.setattr("sevn.runtime.signin.resolve", lambda _name: Resolved(fake, "system"))
    async with connected(tmp_path, monkeypatch) as (host, sender):
        viewer = await caps_session(host, [])
        params = {"runtime": "codex", "op_id": mint_id("op_")}
        reply = ok((await request(sender, "runtime.signin", params))[0])
        assert reply["status"] == "pending"
        assert reply["code"] == code
        assert reply["url"] == "https://auth.openai.com/codex/device"
        for _ in range(20):
            snapshot = ok(
                (
                    await request(
                        sender,
                        "runtime.signin.status",
                        {
                            "request_id": reply["request_id"],
                        },
                    )
                )[0]
            )
            if snapshot["status"] != "pending":
                break
            await asyncio.sleep(0.01)
        assert snapshot["status"] == "complete"
        rows = [tuple(row) for row in fetch_all(tmp_path, "SELECT * FROM op_log")]
        replay = ok((await request(sender, "runtime.signin", params))[0])
        assert_absent(code, snapshot, rows, replay, await drain(viewer))


@pytest.mark.parametrize("problem", [None, "extra query", "registered secret"])
async def test_cursor_link_keeps_challenge_out_of_history(tmp_path, monkeypatch, problem):
    challenge = secrets.token_urlsafe(32)
    url = (
        f"https://cursor.com/loginDeepControl?challenge={challenge}&uuid={uuid4()}"
        "&mode=login&redirectTarget=cli&supportsSelectedTeamLogin=true"
    )
    if problem == "extra query":
        url += f"&verifier={secrets.token_urlsafe(32)}"
    fake = tmp_path / "fake-cursor-cli"
    fake.write_text(
        "#!/bin/sh\n"
        '[ "$*" = login ] && [ "$NO_OPEN_BROWSER" = 1 ] || exit 1\n'
        '[ -z "$CLAUDE_CODE_OAUTH_TOKEN" ] || exit 1\n'
        f"printf 'Open a browser and navigate to this link: {url}\\n'\n",
        encoding="utf-8",
    )
    fake.chmod(0o700)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", secrets.token_urlsafe(32))
    monkeypatch.setattr("sevn.runtime.signin.resolve", lambda _name: Resolved(fake, "system"))
    async with connected(tmp_path, monkeypatch) as (host, sender):
        viewer = await caps_session(host, [])
        params = {"runtime": "cursor-agent", "op_id": mint_id("op_")}
        if problem == "registered secret":
            register("signin canary", challenge)
        result = (await request(sender, "runtime.signin", params))[0]
        rows = [tuple(row) for row in fetch_all(tmp_path, "SELECT * FROM op_log")]
        if problem:
            assert result["e"]["message"] == "runtime did not supply a sign-in prompt"
            assert_absent(challenge, result, rows, await drain(viewer))
            return
        reply = ok(result)
        assert reply["status"] == "pending"
        assert reply["url"] == url
        assert reply.get("code") is None
        for _ in range(20):
            snapshot = ok(
                (
                    await request(
                        sender,
                        "runtime.signin.status",
                        {
                            "request_id": reply["request_id"],
                        },
                    )
                )[0]
            )
            if snapshot["status"] != "pending":
                break
            await asyncio.sleep(0.01)
        assert snapshot["status"] == "complete"
        replay = ok((await request(sender, "runtime.signin", params))[0])
        assert_absent(challenge, snapshot, rows, replay, await drain(viewer))


async def test_opencode_uses_the_pinned_openai_headless_method(tmp_path, monkeypatch):
    code = f"{secrets.token_hex(3).upper()}-{secrets.token_hex(3).upper()}"
    fake = tmp_path / "fake-opencode-cli"
    fake.write_text(
        "#!/bin/sh\n"
        "[ \"$*\" = '--pure auth login --provider openai --method ChatGPT Pro/Plus (headless)' ]"
        " || exit 1\n"
        "printf '◇  Go to: https://auth.openai.com/codex/device\\n'\n"
        f"printf '◇  Enter code: {code}\\n'\n",
        encoding="utf-8",
    )
    fake.chmod(0o700)
    monkeypatch.setattr("sevn.runtime.signin.resolve", lambda _name: Resolved(fake, "system"))
    async with connected(tmp_path, monkeypatch) as (host, sender):
        viewer = await caps_session(host, [])
        params = {"runtime": "opencode", "op_id": mint_id("op_")}
        reply = ok((await request(sender, "runtime.signin", params))[0])
        assert reply["status"] == "pending"
        assert reply["code"] == code
        assert reply["url"] == "https://auth.openai.com/codex/device"
        rows = [tuple(row) for row in fetch_all(tmp_path, "SELECT * FROM op_log")]
        replay = ok((await request(sender, "runtime.signin", params))[0])
        assert_absent(code, rows, replay, await drain(viewer))
