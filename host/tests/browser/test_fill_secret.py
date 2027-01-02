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
    tools = browser_tools(bot.id, agent.id, approved=True)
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
    tools = browser_tools(bot.id, agent.id, approved=True)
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
    tools = browser_tools(bot.id, agent.id, approved=True)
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
    tools = browser_tools(bot.id, agent.id, approved=True)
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
    tools = browser_tools(bot.id, agent.id, approved=True)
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


def _squeezed(value: object) -> str:
    """The strings inside ``value`` without any whitespace, so no respacing can hide a leak."""
    if isinstance(value, dict):
        return "|".join(_squeezed(item) for item in value.values())
    if isinstance(value, list):
        return "|".join(_squeezed(item) for item in value)
    return "".join(str(value).split())


async def _redacted_call(tools: dict[str, Any], name: str) -> dict[str, Any]:
    """One tool result as the model receives it."""
    from sevn.secrets.redact_tools import redact_tool_result

    result = redact_tool_result(await tools[name]())
    assert isinstance(result, dict)
    assert "error" not in result
    return result


async def _signed_in_tabs(tools: dict[str, Any]) -> dict[str, Any]:
    """``browser.tabs`` once the tab list has caught up with the new page title."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 5
    while True:
        listed = await _redacted_call(tools, "browser.tabs")
        if any(tab["title"].startswith("Signed in as") for tab in listed["tabs"]):
            return listed
        assert loop.time() < deadline, f"title never changed: {listed}"
        await asyncio.sleep(0.05)


@pytest.mark.parametrize(
    ("template", "chunk"),
    [
        pytest.param("{0}\n{1}\n{2}", 16, id="newlines"),
        pytest.param("{0}\n{1}\n{2}\n", 120, id="newlines-longer-than-a-name"),
        pytest.param("{0}\r\n{1}\r\n{2}\r\n", 16, id="crlf"),
        pytest.param("{0}\t{1}\t\t{2}", 16, id="tabs"),
        pytest.param("{0}  {1}   {2}", 16, id="consecutive-spaces"),
        pytest.param("  {0}{1}{2}  ", 16, id="leading-and-trailing-spaces"),
        pytest.param(" {0}\r\n  {1}\t {2}\n", 16, id="mixed"),
        pytest.param("{0}\n{1}", 4, id="short-lines"),
        pytest.param("{0}\n\n{1}\n\n{2}", 120, id="blank-lines-longer-than-a-name"),
        pytest.param("{0}  \u00a0{1}\u00a0  {2}", 16, id="non-breaking-spaces"),
        pytest.param("{0}  \u00a0{1}\u00a0  {2}", 120, id="non-breaking-spaces-longer-than-a-name"),
    ],
)
async def test_secret_respaced_by_the_page_never_reaches_the_model(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    chromium: Path,
    pages: FileServer,
    close_browsers: None,
    template: str,
    chunk: int,
) -> None:
    """A one-line field has no newlines, and text and titles collapse spaces. Redaction matches
    exact values, so the forms a page can show must be redacted as well."""
    bot, agent = await browser_bot(tmp_path, monkeypatch, chromium)
    value = template.format(*(secrets.token_hex(chunk // 2) for _ in range(3)))
    secret = await seed_secret(bot.id, "respaced", value)
    tools = browser_tools(bot.id, agent.id, approved=True)
    await tools["browser.open"](url=pages.url("login.html"))
    user_ref, _password, button_ref = await _login_refs(tools, pages.url("login.html"))
    assert await tools["browser.fill_secret"](ref=user_ref, secret=secret) == {"filled": True}

    seen = {"snapshot before submit": await _redacted_call(tools, "browser.snapshot")}
    assert await tools["browser.click"](ref=button_ref) == {"ok": True}
    seen["tabs after submit"] = await _signed_in_tabs(tools)
    seen["snapshot after submit"] = await _redacted_call(tools, "browser.snapshot")

    pieces = _windows(_squeezed(value))
    assert pieces
    leaks = {
        where: count
        for where, result in seen.items()
        if (count := sum(piece in _squeezed(result) for piece in pieces))
    }
    assert leaks == {}, "pieces of the secret reached the model"
    # Every result did echo the field, so the absence above is not vacuous.
    for where, result in seen.items():
        assert "respaced»" in _squeezed(result), where
    assert "respaced»" in seen["snapshot after submit"]["title"]


def test_crlf_secret_variants_include_the_lf_form() -> None:
    """A textarea normalizes CRLF/CR to LF; that form must be registered for redaction."""
    from sevn.browser.tools import _page_variants

    value = "AAAA\r\nBBBB\r\nCCCC"
    assert "AAAA\nBBBB\nCCCC" in _page_variants(value)


def test_origin_normalizes_default_ports_and_case() -> None:
    from sevn.browser.tools import _origin

    assert _origin("HTTPS://Example.COM:443/login") == _origin("https://example.com/other")
    assert _origin("http://127.0.0.1:8080/a") != _origin("http://127.0.0.1:9090/a")


async def test_evaluate_refused_after_fill_secret(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    chromium: Path,
    pages: FileServer,
    close_browsers: None,
) -> None:
    """D7: a secret typed on an origin cannot then be read back by page JavaScript."""
    bot, agent = await browser_bot(tmp_path, monkeypatch, chromium, approval_policy="allow_all")
    secret = await seed_secret(bot.id, "login-password", secrets.token_urlsafe(18))
    tools = browser_tools(bot.id, agent.id, approved=True)
    await tools["browser.open"](url=pages.url("login.html"))
    user_ref, _password, _button = await _login_refs(tools, pages.url("login.html"))
    assert await tools["browser.fill_secret"](ref=user_ref, secret=secret) == {"filled": True}
    refused = await tools["browser.evaluate"](expression="document.title = 'stolen'; 1")
    assert refused["error"] == "origin_scripted"
    assert "assist" in refused["message"]
    assert (await tools["browser.tabs"](action="list"))["tabs"][0]["title"] == "Login fixture"


async def test_evaluate_refused_after_assist(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    chromium: Path,
    pages: FileServer,
    close_browsers: None,
) -> None:
    """D7: page JavaScript cannot read what the user typed on an origin during an assist."""
    import sevn.browser.tools as browser_tools_module

    async def user_logs_in(**_fields: object) -> dict[str, object]:
        return {"done": True}

    monkeypatch.setattr(browser_tools_module, "request_assist", user_logs_in)
    bot, agent = await browser_bot(tmp_path, monkeypatch, chromium, approval_policy="allow_all")
    tools = browser_tools(bot.id, agent.id, approved=True)
    await tools["browser.open"](url=pages.url("login.html"))
    _user, password_ref, _button = await _login_refs(tools, pages.url("login.html"))
    password = secrets.token_urlsafe(18)
    await tools["browser.type"](ref=password_ref, text=password)
    assert await tools["browser.assist"](reason="Log in") == {"done": True}
    refused = await tools["browser.evaluate"](
        expression="document.querySelector('input[type=password]').value"
    )
    assert refused["error"] == "origin_scripted"
    assert password not in json.dumps(refused)
    assert browser_tools_module._states[bot.id].assisted == {f"http://127.0.0.1:{pages.port}"}


@pytest.mark.parametrize("code", ["assist_unavailable", "invalid_params"])
async def test_assist_that_never_opened_leaves_evaluate_alone(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    chromium: Path,
    pages: FileServer,
    close_browsers: None,
    code: str,
) -> None:
    """No card was shown, so the user typed nothing there."""
    import sevn.browser.tools as browser_tools_module
    from sevn.browser.errors import BrowserError

    async def not_shown(**_fields: object) -> dict[str, object]:
        raise BrowserError(code, "not shown")  # pyright: ignore[reportArgumentType] — a code from the parameter list

    monkeypatch.setattr(browser_tools_module, "request_assist", not_shown)
    bot, agent = await browser_bot(tmp_path, monkeypatch, chromium, approval_policy="allow_all")
    tools = browser_tools(bot.id, agent.id, approved=True)
    await tools["browser.open"](url=pages.url("login.html"))
    assert (await tools["browser.assist"](reason="Log in"))["error"] == code
    assert (await tools["browser.evaluate"](expression="1 + 1"))["value"] == 2
    assert browser_tools_module._states[bot.id].assisted == set()


async def test_origin_counts_as_filled_when_typing_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    chromium: Path,
    pages: FileServer,
    close_browsers: None,
) -> None:
    """D7: a typing error after the text reached Chrome still protects the origin."""
    from sevn.browser.element import ElementError, ElementHandle

    async def typed_then_failed(self: ElementHandle, text: str) -> None:
        raise ElementError("no reply")

    bot, agent = await browser_bot(tmp_path, monkeypatch, chromium, approval_policy="allow_all")
    secret = await seed_secret(bot.id, "login-password", secrets.token_urlsafe(18))
    tools = browser_tools(bot.id, agent.id, approved=True)
    await tools["browser.open"](url=pages.url("login.html"))
    user_ref, _password, _button = await _login_refs(tools, pages.url("login.html"))
    monkeypatch.setattr(ElementHandle, "type", typed_then_failed)
    failed = await tools["browser.fill_secret"](ref=user_ref, secret=secret)
    assert failed["error"] == "invalid_params"
    refused = await tools["browser.evaluate"](expression="1 + 1")
    assert refused["error"] == "origin_scripted"


@pytest.mark.parametrize("tool", ["browser.evaluate", "browser.fill_secret"])
async def test_switch_turned_off_during_approval_stops_the_call(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    chromium: Path,
    pages: FileServer,
    close_browsers: None,
    tool: str,
) -> None:
    """The owner approves, but turned the browser off while the card waited."""
    import sevn.browser.tools as browser_tools_module
    from sevn.browser.lifecycle import running
    from sevn.domain.bots import BotService
    from sevn.tools.registry import TurnDeps

    async def approved_after_switch_off(*_args: object) -> None:
        await BotService().update(bot.id, browser_enabled=False, fields={"browser_enabled"})

    bot, agent = await browser_bot(tmp_path, monkeypatch, chromium)
    secret = await seed_secret(bot.id, "login-password", secrets.token_urlsafe(18))
    tools = browser_tools_module.browser_toolset(
        TurnDeps(bot_id=bot.id, agent_id=agent.id, turn_id="turn_fixture")
    )
    assert isinstance(tools, dict)
    await tools["browser.open"](url=pages.url("login.html"))
    user_ref, _password, _button = await _login_refs(tools, pages.url("login.html"))
    monkeypatch.setattr(browser_tools_module, "require_approval", approved_after_switch_off)
    if tool == "browser.evaluate":
        stopped = await tools[tool](expression="document.title = 'ran'; 1")
    else:
        stopped = await tools[tool](ref=user_ref, secret=secret)
    assert stopped["error"] == "disabled"
    browser = running(bot.id)
    assert browser is not None
    page = await browser.page()
    assert await page.evaluate("document.title") == "Login fixture"
    assert await page.evaluate("document.querySelector('#username').value") == ""


async def test_screenshot_refused_after_fill_secret(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    chromium: Path,
    pages: FileServer,
    close_browsers: None,
) -> None:
    """A PNG of the page would show a filled secret to a vision model."""
    bot, agent = await browser_bot(tmp_path, monkeypatch, chromium, approval_policy="allow_all")
    secret = await seed_secret(bot.id, "visible", secrets.token_urlsafe(18))
    tools = browser_tools(bot.id, agent.id, approved=True)
    await tools["browser.open"](url=pages.url("login.html"))
    user_ref, _password, _button = await _login_refs(tools, pages.url("login.html"))
    assert await tools["browser.fill_secret"](ref=user_ref, secret=secret) == {"filled": True}
    refused = await tools["browser.screenshot"]()
    assert isinstance(refused, dict)
    assert refused["error"] == "origin_scripted"
    assert "assist" in refused["message"]
    await tools["browser.navigate"](url=pages.url("nav.html").replace("127.0.0.1", "localhost"))
    shot = await tools["browser.screenshot"]()
    assert not isinstance(shot, dict)


async def test_parallel_fill_secret_and_evaluate_do_not_both_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    chromium: Path,
    pages: FileServer,
    close_browsers: None,
) -> None:
    """D7 under parallel tool calls: one page operation at a time per bot."""
    bot, agent = await browser_bot(tmp_path, monkeypatch, chromium, approval_policy="allow_all")
    secret = await seed_secret(bot.id, "login-password", secrets.token_urlsafe(18))
    tools = browser_tools(bot.id, agent.id, approved=True)
    await tools["browser.open"](url=pages.url("login.html"))
    user_ref, _password, _button = await _login_refs(tools, pages.url("login.html"))
    filled, evaluated = await asyncio.gather(
        tools["browser.fill_secret"](ref=user_ref, secret=secret),
        tools["browser.evaluate"](expression="document.querySelector('#username').value"),
    )
    assert isinstance(filled, dict) and isinstance(evaluated, dict)
    assert sum(item.get("error") == "origin_scripted" for item in (filled, evaluated)) == 1


async def test_fill_secret_without_turn_id_asks_without_typing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    chromium: Path,
    pages: FileServer,
    close_browsers: None,
) -> None:
    """Fail closed without a turn id: record a standalone card and type nothing."""
    from support.chat import fetch_all

    bot, agent = await browser_bot(tmp_path, monkeypatch, chromium)
    secret = await seed_secret(bot.id, "login-password", secrets.token_urlsafe(18))
    tools = browser_tools(bot.id, agent.id)
    await tools["browser.open"](url=pages.url("login.html"))
    user_ref, password_ref, button_ref = await _login_refs(tools, pages.url("login.html"))

    asked = await tools["browser.fill_secret"](ref=password_ref, secret=secret)
    assert asked["error"] == "approval_required"
    pending_id = str(asked["pending_id"])
    assert pending_id.startswith("pend_")
    [row] = fetch_all(
        tmp_path,
        "SELECT kind, status, payload FROM pending_requests WHERE id=?",
        (pending_id,),
    )
    assert (row["kind"], row["status"]) == ("approval", "waiting")
    payload = json.loads(str(row["payload"]))
    assert payload["name"] == "browser.fill_secret"
    assert payload["args"] == {
        "origin": f"http://127.0.0.1:{pages.port}",
        "ref": password_ref,
        "secret": secret,
    }
    assert "(password length 0)" in await _submitted_status(tools, user_ref, button_ref)


async def test_fill_secret_revalidates_ref_after_approval_navigation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    chromium: Path,
    pages: FileServer,
    close_browsers: None,
) -> None:
    """A navigation during the approval wait invalidates the approved element/origin."""
    from sevn.browser.tools import _active_page, _states, browser_toolset
    from sevn.runtime.live_approvals import release_live_approval
    from sevn.tools.registry import TurnDeps
    from support.chat import fetch_all, insert_turn

    bot, agent = await browser_bot(tmp_path, monkeypatch, chromium)
    secret = await seed_secret(bot.id, "login-password", secrets.token_urlsafe(18))
    turn_id = await insert_turn(
        tmp_path,
        agent_id=agent.id,
        thread_id=agent.thread_id,
        job_id="job_fixture",
        status="running",
    )
    tools = browser_toolset(TurnDeps(bot_id=bot.id, agent_id=agent.id, turn_id=turn_id))
    await tools["browser.open"](url=pages.url("login.html"))
    user_ref, password_ref, button_ref = await _login_refs(tools, pages.url("login.html"))

    async def card() -> dict[str, object]:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 5
        while loop.time() < deadline:
            rows = fetch_all(
                tmp_path,
                "SELECT id, payload FROM pending_requests WHERE turn_id=? AND status='waiting'",
                (turn_id,),
            )
            if rows:
                return dict(rows[-1])
            await asyncio.sleep(0.05)
        raise AssertionError("no approval card for fill_secret")

    pending = asyncio.create_task(tools["browser.fill_secret"](ref=password_ref, secret=secret))
    first = await card()
    state = _states[bot.id]
    page = await _active_page(state)
    before = await page.loader_id()
    other = pages.url("nav-2.html").replace("127.0.0.1", "localhost")
    await page.session.send("Page.navigate", {"url": other})
    for _ in range(100):
        if await page.loader_id() != before:
            break
        await asyncio.sleep(0.05)
    else:
        raise AssertionError("the page did not navigate while approval was pending")
    release_live_approval(str(first["id"]), "approve")
    result = await pending
    assert result["error"] == "stale_ref"
    assert f"http://127.0.0.1:{pages.port}" not in state.secret_filled

    await tools["browser.navigate"](url=pages.url("login.html"))
    user_ref, _password_ref, button_ref = await _login_refs(tools, pages.url("login.html"))
    assert "(password length 0)" in await _submitted_status(tools, user_ref, button_ref)


async def test_fill_secret_requires_approval_naming_origin_and_handle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    chromium: Path,
    pages: FileServer,
    close_browsers: None,
) -> None:
    """Critical: fill_secret asks the owner, naming the origin, ref and handle."""
    from sevn.browser.tools import browser_toolset
    from sevn.runtime.live_approvals import release_live_approval
    from sevn.tools.registry import TurnDeps
    from support.chat import fetch_all, insert_turn

    bot, agent = await browser_bot(tmp_path, monkeypatch, chromium)
    secret = await seed_secret(bot.id, "login-password", secrets.token_urlsafe(18))
    turn_id = await insert_turn(
        tmp_path,
        agent_id=agent.id,
        thread_id=agent.thread_id,
        job_id="job_fixture",
        status="running",
    )
    tools = browser_toolset(TurnDeps(bot_id=bot.id, agent_id=agent.id, turn_id=turn_id))
    await tools["browser.open"](url=pages.url("login.html"))
    user_ref, password_ref, button_ref = await _login_refs(tools, pages.url("login.html"))

    async def card() -> dict[str, object]:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 5
        while loop.time() < deadline:
            rows = fetch_all(
                tmp_path,
                "SELECT id, payload FROM pending_requests WHERE turn_id=? AND status='waiting'",
                (turn_id,),
            )
            if rows:
                return dict(rows[-1])
            await asyncio.sleep(0.05)
        raise AssertionError("no approval card for fill_secret")

    denied = asyncio.create_task(tools["browser.fill_secret"](ref=password_ref, secret=secret))
    first = await card()
    payload = json.loads(str(first["payload"]))
    assert payload["name"] == "browser.fill_secret"
    assert payload["args"]["origin"] == f"http://127.0.0.1:{pages.port}"
    assert payload["args"]["ref"] == password_ref
    assert payload["args"]["secret"] == secret
    release_live_approval(str(first["id"]), "deny")
    assert (await denied)["error"] == "approval_required"
    assert "(password length 0)" in await _submitted_status(tools, user_ref, button_ref)

    approved = asyncio.create_task(tools["browser.fill_secret"](ref=password_ref, secret=secret))
    second = await card()
    release_live_approval(str(second["id"]), "approve")
    assert await approved == {"filled": True}


async def test_fill_secret_is_deferred_for_approval_in_a_turn(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    chromium: Path,
    pages: FileServer,
    close_browsers: None,
) -> None:
    """A live Pydantic AI turn waits for approval before fill_secret runs."""
    from support.computer import run_turn

    bot, agent = await browser_bot(tmp_path, monkeypatch, chromium, approval_policy="ask")
    secret = await seed_secret(bot.id, "login-password", secrets.token_urlsafe(18))

    def fill_step(record: Any) -> tuple[str, dict[str, Any]]:
        snapshot = next(
            part.content["snapshot"]
            for part in reversed(record.returns)
            if part.tool_name == "browser.snapshot"
        )
        return (
            "browser.fill_secret",
            {"ref": ref_for(snapshot, "textbox", "Password"), "secret": secret},
        )

    record = await run_turn(
        bot,
        agent,
        [
            ("search_tools", {"queries": ["browser"]}),
            ("browser.open", {"url": pages.url("login.html")}),
            ("browser.snapshot", {}),
            fill_step,
        ],
    )
    assert "browser.fill_secret" in record.approvals()
    origin = f"http://127.0.0.1:{pages.port}"
    [approval] = [
        call
        for event in record.events
        if event.kind == "turn_finished" and event.approvals
        for call in event.approvals
        if call.name == "browser.fill_secret"
    ]
    assert approval.args["origin"] == origin
    assert approval.metadata is not None and approval.metadata["origin"] == origin
    descriptions = [
        tool.description
        for info in record.infos
        for tool in info.function_tools
        if tool.name == "browser.fill_secret"
    ]
    assert descriptions and all(
        description is not None and "Pass the handle" in description for description in descriptions
    )
    tools = browser_tools(bot.id, agent.id, approved=True)
    user_ref, _password_ref, button_ref = await _login_refs(tools, pages.url("login.html"))
    assert "(password length 0)" in await _submitted_status(tools, user_ref, button_ref)


async def test_pydantic_fill_secret_approval_card_names_origin_and_rejects_navigation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    chromium: Path,
    pages: FileServer,
    close_browsers: None,
) -> None:
    """A live Pydantic turn shows origin on the card and rejects a moved page."""
    from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart
    from pydantic_ai.models.function import FunctionModel
    from sevn.browser.tools import _active_page, _states
    from sevn.runtime.models import use_model
    from sevn.runtime.worker import bind
    from support.chat import connected, fetch_all, load_modules, mint_id, ok, poll_rows, request

    home = tmp_path
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.toml").write_text(browser_toml(chromium), encoding="utf-8")
    login = pages.url("login.html")
    origin = f"http://127.0.0.1:{pages.port}"
    load_modules("sevn.api.bots", "sevn.api.messages", "sevn.api.pending")
    async with connected(home, monkeypatch) as (host, client):
        bind(host.hub)
        created = ok(
            (
                await request(
                    client,
                    "bots.create",
                    {"name": "Pydantic fill", "op_id": mint_id("op_")},
                )
            )[0]
        )
        bot_id = str(created["id"])
        handle = await seed_secret(bot_id, "login-password", secrets.token_urlsafe(18))
        returns: list[Any] = []

        def respond(messages: list[Any], info: Any) -> ModelResponse:
            del info
            returns[:] = [
                part.content
                for message in messages
                for part in message.parts
                if isinstance(part, ToolReturnPart)
            ]
            step = len(returns)
            if step == 0:
                call = ("search_tools", {"queries": ["browser"]})
            elif step == 1:
                call = ("browser.open", {"url": login})
            elif step == 2:
                call = ("browser.snapshot", {})
            elif step == 3:
                snapshot = next(
                    item["snapshot"]
                    for item in reversed(returns)
                    if isinstance(item, dict) and "snapshot" in item
                )
                call = (
                    "browser.fill_secret",
                    {"ref": ref_for(snapshot, "textbox", "Password"), "secret": handle},
                )
            else:
                return ModelResponse(parts=[TextPart("done")])
            return ModelResponse(
                parts=[ToolCallPart(call[0], call[1], tool_call_id=mint_id("call_"))]
            )

        use_model(FunctionModel(respond))
        try:
            sent = ok(
                (
                    await request(
                        client,
                        "messages.send",
                        {"bot_id": bot_id, "text": "Log in", "op_id": mint_id("op_")},
                    )
                )[0]
            )
            await poll_rows(
                home,
                "SELECT id FROM pending_requests WHERE kind='approval' AND status='waiting'",
                (),
                lambda rows: bool(rows),
                timeout_s=60,
            )
            [pending] = fetch_all(
                home,
                "SELECT id, payload FROM pending_requests "
                "WHERE kind='approval' AND status='waiting'",
            )
            payload = json.loads(str(pending["payload"]))
            assert payload["name"] == "browser.fill_secret"
            assert payload["args"]["origin"] == origin
            assert payload["origin"] == origin

            state = _states[bot_id]
            page = await _active_page(state)
            before = await page.loader_id()
            await page.session.send(
                "Page.navigate",
                {"url": pages.url("nav-2.html").replace("127.0.0.1", "localhost")},
            )
            for _ in range(100):
                if await page.loader_id() != before:
                    break
                await asyncio.sleep(0.05)
            else:
                raise AssertionError("the page did not navigate while approval was pending")
            ok(
                (
                    await request(
                        client,
                        "pending.answer",
                        {
                            "pending_id": str(pending["id"]),
                            "answer": "approve",
                            "op_id": mint_id("op_"),
                        },
                    )
                )[0]
            )
            await poll_rows(
                home,
                "SELECT status FROM jobs WHERE id=?",
                (str(sent["job_id"]),),
                lambda rows: bool(rows) and rows[0]["status"] in {"done", "failed"},
                timeout_s=60,
            )
            rows = fetch_all(home, "SELECT id FROM agents WHERE bot_id=?", (bot_id,))
            agent_id = str(rows[0]["id"])
            tools = browser_tools(bot_id, agent_id, approved=True)
            await tools["browser.navigate"](url=login)
            user_ref, _password_ref, button_ref = await _login_refs(tools, login)
            assert "(password length 0)" in await _submitted_status(tools, user_ref, button_ref)
        finally:
            use_model(None)


async def test_pydantic_fill_secret_in_eval_case_is_recorded_not_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    chromium: Path,
    close_browsers: None,
) -> None:
    """The Pydantic wrapper delegates to the eval case recorded stub without launching Chrome."""
    from sevn.browser.lifecycle import running
    from sevn.domain.workspace import pin_workspace, unpin_workspace
    from support.chat import fetch_all
    from support.computer import run_turn

    bot, agent = await browser_bot(tmp_path, monkeypatch, chromium)
    root = tmp_path / "case"
    root.mkdir()
    pin_workspace(agent.id, root)
    try:
        record = await run_turn(
            bot,
            agent,
            [
                ("search_tools", {"queries": ["browser"]}),
                (
                    "browser.fill_secret",
                    {"ref": "e1", "secret": "secret://bot/login-password"},
                ),
                ("browser.evaluate", {"expression": "document.title = 'x'; 1"}),
            ],
        )
        [filled] = record.returned("browser.fill_secret")
        [evaluated] = record.returned("browser.evaluate")
        assert "not carried out" in str(filled)
        assert "not carried out" in str(evaluated)
        assert record.approvals() == []
        assert running(bot.id) is None
        assert fetch_all(tmp_path, "SELECT bot_id FROM browser_profiles") == []
    finally:
        unpin_workspace(agent.id)


async def test_approved_fill_secret_origin_binding_rejects_changed_origin(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    chromium: Path,
    pages: FileServer,
    close_browsers: None,
) -> None:
    """The origin recorded on the approval row is enforced on resume."""
    from sevn.browser.tools import approved_fill_secret_origin, expected_fill_origin
    from sevn.domain.ids import new_id
    from sevn.domain.session import open_session
    from sevn.store.db import utcnow
    from sevn.store.models import PendingRequest
    from support.chat import insert_turn

    bot, agent = await browser_bot(tmp_path, monkeypatch, chromium)
    secret = await seed_secret(bot.id, "login-password", secrets.token_urlsafe(18))
    tools = browser_tools(bot.id, agent.id, approved=True)
    await tools["browser.open"](url=pages.url("login.html"))
    user_ref, password_ref, button_ref = await _login_refs(tools, pages.url("login.html"))
    origin = f"http://127.0.0.1:{pages.port}"
    call_id = new_id("call_")
    turn_id = await insert_turn(
        tmp_path,
        agent_id=agent.id,
        thread_id=agent.thread_id,
        job_id="job_fixture",
        status="running",
    )
    async with open_session() as session:
        session.add(
            PendingRequest(
                id=new_id("pend_"),
                turn_id=turn_id,
                agent_id=agent.id,
                kind="approval",
                tool_call_id=call_id,
                payload={
                    "name": "browser.fill_secret",
                    "args": {"origin": origin, "ref": password_ref, "secret": secret},
                    "origin": origin,
                    "risk": "high",
                },
                answer={"decision": "approve"},
                status="resolved",
                created_at=utcnow(),
            )
        )
        await session.commit()
    assert await approved_fill_secret_origin(call_id) == origin
    with expected_fill_origin("http://127.0.0.1:1"):
        refused = await tools["browser.fill_secret"](ref=password_ref, secret=secret)
    assert refused["error"] == "stale_ref"
    _user_ref, _password_ref, _button_ref = await _login_refs(tools, pages.url("login.html"))
    user_ref, password_ref, button_ref = _user_ref, _password_ref, _button_ref
    assert "(password length 0)" in await _submitted_status(tools, user_ref, button_ref)

    user_ref, password_ref, button_ref = await _login_refs(tools, pages.url("login.html"))
    with expected_fill_origin(origin):
        assert await tools["browser.fill_secret"](ref=password_ref, secret=secret) == {
            "filled": True
        }


async def test_short_respaced_form_does_not_redact_ordinary_text(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    chromium: Path,
    pages: FileServer,
    close_browsers: None,
) -> None:
    """A respaced form under 8 characters is an ordinary word: the page must stay readable."""
    from sevn.secrets.registry import registered_secrets

    bot, agent = await browser_bot(tmp_path, monkeypatch, chromium)
    secret = await seed_secret(bot.id, "short", "Sign\nin")
    tools = browser_tools(bot.id, agent.id, approved=True)
    await tools["browser.open"](url=pages.url("login.html"))
    _user, password_ref, button_ref = await _login_refs(tools, pages.url("login.html"))
    assert await tools["browser.fill_secret"](ref=password_ref, secret=secret) == {"filled": True}

    known = {value for value, _name in registered_secrets()}
    assert "Sign\nin" in known
    assert known.isdisjoint({"Sign in", "Signin"})
    snap = (await _redacted_call(tools, "browser.snapshot"))["snapshot"]
    assert ref_for(snap, "button", "Sign in") == button_ref
    assert 'heading "Sign in to the fixture"' in snap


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
                        client,
                        "bots.create",
                        {
                            "name": "Canary browser",
                            "approval_policy": "allow_all",
                            "op_id": mint_id("op_"),
                        },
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
