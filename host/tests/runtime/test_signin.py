"""An owner can see a CLI challenge without persisting or publishing its code."""

from __future__ import annotations

import asyncio
import secrets

from sevn.runtime.installs import Resolved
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
