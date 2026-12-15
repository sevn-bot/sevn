"""``browser.fill_secret``: a secret handle typed host-side (plan 0060 D7, W3, K-CANARY).

The model passes ``secret://…``; the host resolves it and types it with
``Input.insertText``. The value never appears in tool args, results, logs,
events, stored messages, model requests or frames. A page origin where
``browser.evaluate`` ran this session is refused (``origin_scripted``).
"""

from __future__ import annotations

import asyncio
import json
import re
import secrets
from pathlib import Path
from typing import Any

import pytest
from support.browser import browser_bot, browser_toml, browser_tools, ref_for, seed_secret
from support.canary import canary, note_model_request
from support.chat import connected, load_modules, mint_id, ok, poll_rows, request
from support.fileserver import FileServer


async def _login_refs(tools: dict[str, Any], url: str) -> tuple[str, str, str]:
    await tools["browser.navigate"](url=url)
    snap = (await tools["browser.snapshot"]())["snapshot"]
    return (
        ref_for(snap, "textbox", "Username"),
        ref_for(snap, "textbox", "Password"),
        ref_for(snap, "button", "Sign in"),
    )


async def _submitted_status(tools: dict[str, Any], user_ref: str, button_ref: str) -> str:
    await tools["browser.type"](ref=user_ref, text="fixture-user")
    await tools["browser.click"](ref=button_ref)
    return (await tools["browser.snapshot"]())["snapshot"]


async def test_fill_secret_value_not_in_args_or_result(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    chromium: Path,
    pages: FileServer,
    close_browsers: None,
) -> None:
    bot, agent = await browser_bot(tmp_path, monkeypatch, chromium)
    value = secrets.token_urlsafe(18)
    secret = await seed_secret(bot.id, "login-password", value)
    tools = browser_tools(bot.id, agent.id)
    await tools["browser.open"](url=pages.url("login.html"))
    user_ref, password_ref, button_ref = await _login_refs(tools, pages.url("login.html"))
    args = {"ref": password_ref, "secret": secret}
    result = await tools["browser.fill_secret"](**args)
    assert result == {"filled": True}
    assert value not in json.dumps(args)
    status = await _submitted_status(tools, user_ref, button_ref)
    assert f"Signed in as fixture-user (password length {len(value)})" in status
    assert value not in status


async def test_fill_secret_refused_on_scripted_origin(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    chromium: Path,
    pages: FileServer,
    close_browsers: None,
) -> None:
    """After evaluate ran on an origin, fill_secret there is refused; other origins work."""
    bot, agent = await browser_bot(tmp_path, monkeypatch, chromium, approval_policy="allow_all")
    value = secrets.token_urlsafe(18)
    secret = await seed_secret(bot.id, "login-password", value)
    tools = browser_tools(bot.id, agent.id)
    scripted = pages.url("login.html")
    await tools["browser.open"](url=scripted)
    assert (await tools["browser.evaluate"](expression="1 + 1"))["value"] == 2
    user_ref, password_ref, button_ref = await _login_refs(tools, scripted)
    refused = await tools["browser.fill_secret"](ref=password_ref, secret=secret)
    assert refused["error"] == "origin_scripted"
    assert "assist" in refused["message"]
    status = await _submitted_status(tools, user_ref, button_ref)
    assert "(password length 0)" in status

    other = scripted.replace("127.0.0.1", "localhost")
    user_ref, password_ref, button_ref = await _login_refs(tools, other)
    assert await tools["browser.fill_secret"](ref=password_ref, secret=secret) == {"filled": True}
    status = await _submitted_status(tools, user_ref, button_ref)
    assert f"(password length {len(value)})" in status


@pytest.mark.parametrize(
    ("secret", "code"),
    [
        ("secret://bot/missing-password", "not_found"),
        ("plain-text-password", "invalid_params"),
        ("secret://nowhere/x", "invalid_params"),
    ],
)
async def test_fill_secret_bad_handle_types_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    chromium: Path,
    pages: FileServer,
    close_browsers: None,
    secret: str,
    code: str,
) -> None:
    bot, agent = await browser_bot(tmp_path, monkeypatch, chromium)
    tools = browser_tools(bot.id, agent.id)
    await tools["browser.open"](url=pages.url("login.html"))
    user_ref, password_ref, button_ref = await _login_refs(tools, pages.url("login.html"))
    result = await tools["browser.fill_secret"](ref=password_ref, secret=secret)
    assert result["error"] == code
    assert secret not in json.dumps(result) or code == "not_found"
    status = await _submitted_status(tools, user_ref, button_ref)
    assert "(password length 0)" in status


async def test_fill_secret_needs_a_fresh_ref(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    chromium: Path,
    pages: FileServer,
    close_browsers: None,
) -> None:
    bot, agent = await browser_bot(tmp_path, monkeypatch, chromium)
    secret = await seed_secret(bot.id, "login-password", secrets.token_urlsafe(18))
    tools = browser_tools(bot.id, agent.id)
    await tools["browser.open"](url=pages.url("login.html"))
    _user, password_ref, _button = await _login_refs(tools, pages.url("login.html"))
    await tools["browser.navigate"](url=pages.url("nav-2.html"))
    stale = await tools["browser.fill_secret"](ref=password_ref, secret=secret)
    assert stale["error"] == "stale_ref"


def _windows(text: str, size: int = 8) -> set[str]:
    """Every ``size``-character slice of ``text``: the pieces a partial leak would show."""
    return {text[start : start + size] for start in range(len(text) - size + 1)}


@pytest.mark.parametrize(
    "separator",
    [pytest.param("", id="plain"), pytest.param("   ", id="consecutive-spaces")],
)
@pytest.mark.parametrize(
    "length", [pytest.param(48, id="short"), pytest.param(320, id="longer-than-a-name")]
)
async def test_secret_in_a_visible_field_is_absent_from_the_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    chromium: Path,
    pages: FileServer,
    close_browsers: None,
    length: int,
    separator: str,
) -> None:
    """A text field echoes what was filled. Snapshots shorten long names and collapse spaces,
    so the value must be redacted first: afterwards it no longer matches what is registered."""
    from sevn.secrets.redact_tools import redact_tool_result

    bot, agent = await browser_bot(tmp_path, monkeypatch, chromium)
    value = separator.join(secrets.token_hex(8) for _ in range(length // 16))
    secret = await seed_secret(bot.id, "visible-token", value)
    tools = browser_tools(bot.id, agent.id)
    await tools["browser.open"](url=pages.url("login.html"))
    user_ref, _password, _button = await _login_refs(tools, pages.url("login.html"))
    assert await tools["browser.fill_secret"](ref=user_ref, secret=secret) == {"filled": True}

    result = redact_tool_result(await tools["browser.snapshot"]())
    assert isinstance(result, dict)
    shown = json.dumps(result, ensure_ascii=False)
    leaked = {
        piece for piece in _windows(value) | _windows(" ".join(value.split())) if piece in shown
    }
    assert not leaked, f"{len(leaked)} pieces of the secret reached the model"
    # The field was read back with its content, so the absence above is not vacuous.
    assert "visible-token»" in result["snapshot"]


_REF = re.compile(r'textbox "(Password|Username)[^\n]*?\[ref=(e\d+)\]')


async def test_canary_fill_secret_never_leaves_the_host(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    chromium: Path,
    pages: FileServer,
    close_browsers: None,
) -> None:
    """K-CANARY: a full turn fills the canary through a handle; no capture holds it."""
    from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart
    from pydantic_ai.models.function import FunctionModel
    from sevn.runtime.models import use_model
    from sevn.runtime.worker import bind

    home = tmp_path
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.toml").write_text(browser_toml(chromium), encoding="utf-8")
    login = pages.url("login.html")
    load_modules("sevn.api.bots", "sevn.api.messages", "sevn.api.pending")
    async with connected(home, monkeypatch) as (host, client):
        bind(host.hub)
        with canary() as probe:
            probe.watch(client)
            created = ok(
                (
                    await request(
                        client, "bots.create", {"name": "Canary browser", "op_id": mint_id("op_")}
                    )
                )[0]
            )
            handle = await seed_secret(created["id"], "login-password", probe.value)
            returns: list[str] = []
            calls: list[tuple[str, dict[str, Any]]] = []

            def respond(messages: list[Any], info: Any) -> ModelResponse:
                note_model_request({"model_name": "canary_browser", "messages": repr(messages)})
                returns[:] = [
                    json.dumps(part.content, default=str)
                    for message in messages
                    for part in message.parts
                    if isinstance(part, ToolReturnPart)
                ]
                step = len(calls)
                if step == 0:
                    call = ("search_tools", {"queries": ["browser"]})
                elif step == 1:
                    call = ("browser.open", {"url": login})
                elif step == 2:
                    call = ("browser.snapshot", {})
                elif step == 3:
                    refs = dict(_REF.findall(json.loads(returns[-1])["snapshot"]))
                    call = ("browser.fill_secret", {"ref": refs["Password"], "secret": handle})
                else:
                    return ModelResponse(parts=[TextPart("filled the form")])
                calls.append(call)
                name, args = call
                return ModelResponse(
                    parts=[ToolCallPart(name, args, tool_call_id=mint_id("call_"))]
                )

            use_model(FunctionModel(respond))
            try:
                sent = ok(
                    (
                        await request(
                            client,
                            "messages.send",
                            {
                                "bot_id": created["id"],
                                "text": "Log in to the fixture",
                                "op_id": mint_id("op_"),
                            },
                        )
                    )[0]
                )
                await poll_rows(
                    home,
                    "SELECT status FROM jobs WHERE id=?",
                    (sent["job_id"],),
                    lambda rows: bool(rows) and rows[0]["status"] in {"done", "failed"},
                    timeout_s=60,
                )
            finally:
                use_model(None)
            assert [name for name, _args in calls][-1] == "browser.fill_secret"
            assert any('"filled": true' in item for item in returns), returns
            assert all(probe.value not in json.dumps(args) for _name, args in calls)
            await asyncio.sleep(0.2)
            probe.assert_absent(probe.value)
