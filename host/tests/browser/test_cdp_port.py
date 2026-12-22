"""Ported CDP engine behaviour, pinned against a fake CDP server (plan 0060 D1, W2).

These are the legacy engine's own transport, lifecycle, page, element and
redaction tests, moved onto the new package paths (``sevn.browser.*``) with the
legacy registry coupling dropped. No Chrome runs here; ``test_engine.py`` drives
real headless Chromium.
"""

from __future__ import annotations

import asyncio
import base64
import json
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from fakes.fake_cdp import FakeCDPServer

# --- cdp transport -----------------------------------------------------------


async def test_send_correlates_reply(fake_cdp: FakeCDPServer) -> None:
    from sevn.browser.cdp import CDPConnection

    fake_cdp.set_result("Browser.getVersion", {"product": "FakeChrome/1.0"})
    conn = await CDPConnection.connect(fake_cdp.ws_url)
    try:
        result = await conn.send("Browser.getVersion")
        assert result["product"] == "FakeChrome/1.0"
    finally:
        await conn.close()


async def test_concurrent_sends_match_ids(fake_cdp: FakeCDPServer) -> None:
    from sevn.browser.cdp import CDPConnection

    fake_cdp.on_command("Echo.a", lambda _m: {"who": "a"})
    fake_cdp.on_command("Echo.b", lambda _m: {"who": "b"})
    conn = await CDPConnection.connect(fake_cdp.ws_url)
    try:
        first, second = await asyncio.gather(conn.send("Echo.a"), conn.send("Echo.b"))
        assert first["who"] == "a"
        assert second["who"] == "b"
        ids = [item["id"] for item in fake_cdp.received]
        assert len(set(ids)) == len(ids)
    finally:
        await conn.close()


async def test_error_reply_raises_cdp_error(fake_cdp: FakeCDPServer) -> None:
    from sevn.browser.cdp import CDPConnection, CDPError

    fake_cdp.set_result("DOM.querySelector", {"__error__": {"code": -32000, "message": "no node"}})
    conn = await CDPConnection.connect(fake_cdp.ws_url)
    try:
        with pytest.raises(CDPError) as excinfo:
            await conn.send("DOM.querySelector")
        assert excinfo.value.code == -32000
        assert "no node" in excinfo.value.message
    finally:
        await conn.close()


async def test_wait_for_event_and_timeout(fake_cdp: FakeCDPServer) -> None:
    from sevn.browser.cdp import CDPConnection

    conn = await CDPConnection.connect(fake_cdp.ws_url)
    try:
        waiter = asyncio.ensure_future(conn.wait_for("Page.loadEventFired", timeout=2.0))
        await asyncio.sleep(0.05)
        await fake_cdp.push_event("Page.loadEventFired", {"timestamp": 1.0})
        message = await asyncio.wait_for(waiter, timeout=2.0)
        assert message["method"] == "Page.loadEventFired"
        with pytest.raises(TimeoutError):
            await conn.wait_for("Never.happens", timeout=0.1)
    finally:
        await conn.close()


async def test_listener_receives_events_until_disposed(fake_cdp: FakeCDPServer) -> None:
    from sevn.browser.cdp import CDPConnection

    seen: list[dict[str, object]] = []
    conn = await CDPConnection.connect(fake_cdp.ws_url)
    try:
        dispose = conn.on("Target.targetCreated", seen.append)
        await fake_cdp.push_event("Target.targetCreated", {"targetInfo": {"targetId": "t1"}})
        await asyncio.sleep(0.05)
        assert len(seen) == 1
        dispose()
        await fake_cdp.push_event("Target.targetCreated", {"targetInfo": {"targetId": "t2"}})
        await asyncio.sleep(0.05)
        assert len(seen) == 1
    finally:
        await conn.close()


async def test_session_demux_ignores_other_sessions(fake_cdp: FakeCDPServer) -> None:
    from sevn.browser.cdp import CDPConnection, CDPSession

    conn = await CDPConnection.connect(fake_cdp.ws_url)
    try:
        session = CDPSession(conn, "S1", target_id="t1")
        waiter = asyncio.ensure_future(session.wait_for("Page.frameNavigated", timeout=2.0))
        await asyncio.sleep(0.05)
        await fake_cdp.push_event("Page.frameNavigated", {"frame": {}}, session_id="S2")
        await asyncio.sleep(0.05)
        assert not waiter.done()
        await fake_cdp.push_event("Page.frameNavigated", {"frame": {"id": "f1"}}, session_id="S1")
        message = await asyncio.wait_for(waiter, timeout=2.0)
        assert message["sessionId"] == "S1"
    finally:
        await conn.close()


async def test_session_send_injects_session_id(fake_cdp: FakeCDPServer) -> None:
    from sevn.browser.cdp import CDPConnection, CDPSession

    fake_cdp.set_result("Page.navigate", {"frameId": "f1"})
    conn = await CDPConnection.connect(fake_cdp.ws_url)
    try:
        await CDPSession(conn, "SID-9").send("Page.navigate", {"url": "http://127.0.0.1/"})
        [navigate] = fake_cdp.sent("Page.navigate")
        assert navigate["sessionId"] == "SID-9"
    finally:
        await conn.close()


async def test_send_after_close_raises(fake_cdp: FakeCDPServer) -> None:
    from sevn.browser.cdp import CDPConnection

    conn = await CDPConnection.connect(fake_cdp.ws_url)
    await conn.close()
    assert conn.closed is True
    with pytest.raises(RuntimeError):
        await conn.send("Browser.getVersion")


async def test_pending_commands_fail_when_the_socket_drops(fake_cdp: FakeCDPServer) -> None:
    """A command in flight must not hang forever when Chrome goes away."""
    from sevn.browser.cdp import CDPConnection

    fake_cdp.hold("Browser.getVersion")
    conn = await CDPConnection.connect(fake_cdp.ws_url)
    try:
        pending = asyncio.ensure_future(conn.send("Browser.getVersion"))
        await asyncio.sleep(0.1)
        assert not pending.done()
        await fake_cdp.stop()
        with pytest.raises((RuntimeError, ConnectionError)):
            await asyncio.wait_for(pending, timeout=3.0)
        assert conn.closed is True
    finally:
        await conn.close()


# --- lifecycle: targets and tabs ---------------------------------------------


async def test_auto_attach_event_populates_page_sessions(fake_cdp: FakeCDPServer) -> None:
    from sevn.browser.cdp import CDPSession
    from sevn.browser.lifecycle import CDPBrowserSession

    session = await CDPBrowserSession.attach_ws(fake_cdp.ws_url)
    try:
        auto = fake_cdp.sent("Target.setAutoAttach")
        assert auto, "the browser session must turn on auto-attach"
        assert auto[0]["params"].get("flatten") is True
        await fake_cdp.push_event(
            "Target.attachedToTarget",
            {"sessionId": "S1", "targetInfo": {"targetId": "t1", "type": "page"}},
        )
        await asyncio.sleep(0.05)
        page = await session.session_for("t1")
        assert isinstance(page, CDPSession)
        assert page.session_id == "S1"
        assert page.target_id == "t1"
    finally:
        await session.disconnect()


async def test_detach_event_drops_session(fake_cdp: FakeCDPServer) -> None:
    from sevn.browser.lifecycle import CDPBrowserSession

    session = await CDPBrowserSession.attach_ws(fake_cdp.ws_url)
    try:
        await fake_cdp.push_event(
            "Target.attachedToTarget",
            {"sessionId": "S2", "targetInfo": {"targetId": "t2", "type": "page"}},
        )
        await asyncio.sleep(0.05)
        await fake_cdp.push_event("Target.detachedFromTarget", {"sessionId": "S2"})
        await asyncio.sleep(0.05)
        fake_cdp.set_result("Target.attachToTarget", {"sessionId": "S2-new"})
        page = await session.session_for("t2")
        assert page.session_id == "S2-new"
    finally:
        await session.disconnect()


async def test_list_tabs_filters_pages(fake_cdp: FakeCDPServer) -> None:
    from sevn.browser.lifecycle import CDPBrowserSession

    fake_cdp.set_result(
        "Target.getTargets",
        {
            "targetInfos": [
                {"targetId": "p1", "type": "page", "url": "http://127.0.0.1/a", "title": "A"},
                {"targetId": "bg", "type": "background_page", "url": "x", "title": "bg"},
                {"targetId": "p2", "type": "page", "url": "http://127.0.0.1/b", "title": "B"},
            ]
        },
    )
    session = await CDPBrowserSession.attach_ws(fake_cdp.ws_url)
    try:
        tabs = await session.list_tabs(active_id="p2")
        assert [tab["target_id"] for tab in tabs] == ["p1", "p2"]
        assert tabs[1]["active"] is True
        assert tabs[0]["active"] is False
        assert tabs[0]["title"] == "A"
        assert tabs[0]["url"] == "http://127.0.0.1/a"
    finally:
        await session.disconnect()


async def test_open_close_activate_tab(fake_cdp: FakeCDPServer) -> None:
    from sevn.browser.lifecycle import CDPBrowserSession

    fake_cdp.set_result("Target.createTarget", {"targetId": "new-1"})
    fake_cdp.set_result("Target.closeTarget", {"success": True})
    fake_cdp.set_result("Target.activateTarget", {})
    session = await CDPBrowserSession.attach_ws(fake_cdp.ws_url)
    try:
        opened = await session.open_tab("http://127.0.0.1/x")
        assert opened["target_id"] == "new-1"
        assert opened["url"] == "http://127.0.0.1/x"
        assert await session.close_tab("new-1") == {"target_id": "new-1", "closed": True}
        assert await session.activate_tab("p9") == {"target_id": "p9", "active": True}
        assert fake_cdp.sent("Target.createTarget")[0]["params"]["url"] == "http://127.0.0.1/x"
    finally:
        await session.disconnect()


async def test_session_for_attaches_on_demand_and_caches(fake_cdp: FakeCDPServer) -> None:
    from sevn.browser.lifecycle import CDPBrowserSession

    fake_cdp.set_result("Target.attachToTarget", {"sessionId": "SX"})
    session = await CDPBrowserSession.attach_ws(fake_cdp.ws_url)
    try:
        page = await session.session_for("t-unknown")
        assert page.session_id == "SX"
        [attach] = fake_cdp.sent("Target.attachToTarget")
        assert attach["params"] == {"targetId": "t-unknown", "flatten": True}
        assert await session.session_for("t-unknown") is page
        assert len(fake_cdp.sent("Target.attachToTarget")) == 1
    finally:
        await session.disconnect()


@contextmanager
def _version_endpoint(body: bytes, status: int = 200) -> Iterator[str]:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(status if self.path == "/json/version" else 404)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


def test_fetch_browser_ws_url_reads_json_version() -> None:
    from sevn.browser.lifecycle import fetch_browser_ws_url

    ws = "ws://127.0.0.1:9222/devtools/browser/abc"
    with _version_endpoint(json.dumps({"webSocketDebuggerUrl": ws}).encode()) as base:
        assert fetch_browser_ws_url(base) == ws


def test_fetch_browser_ws_url_unreachable_raises() -> None:
    from sevn.browser.lifecycle import fetch_browser_ws_url

    with _version_endpoint(b"{}") as base:
        pass
    with pytest.raises(RuntimeError):
        fetch_browser_ws_url(base, timeout=1.0)
    with _version_endpoint(b"{}") as base, pytest.raises(RuntimeError):
        fetch_browser_ws_url(base, timeout=1.0)


# --- page --------------------------------------------------------------------


async def _page(fake_cdp: FakeCDPServer) -> tuple[Any, Any]:
    from sevn.browser.cdp import CDPConnection, CDPSession
    from sevn.browser.page import Page

    conn = await CDPConnection.connect(fake_cdp.ws_url)
    return Page(CDPSession(conn)), conn


async def test_goto_no_wait_returns_frame(fake_cdp: FakeCDPServer) -> None:
    fake_cdp.set_result("Page.navigate", {"frameId": "f1"})
    page, conn = await _page(fake_cdp)
    try:
        out = await page.goto("http://127.0.0.1/a", wait_until="none")
        assert out == {"url": "http://127.0.0.1/a", "frame_id": "f1"}
        assert fake_cdp.sent("Page.navigate")[0]["params"]["url"] == "http://127.0.0.1/a"
    finally:
        await conn.close()


async def test_goto_navigation_error_raises_page_error(fake_cdp: FakeCDPServer) -> None:
    from sevn.browser.page import PageError

    fake_cdp.set_result("Page.navigate", {"errorText": "net::ERR_NAME_NOT_RESOLVED"})
    page, conn = await _page(fake_cdp)
    try:
        with pytest.raises(PageError, match="ERR_NAME_NOT_RESOLVED"):
            await page.goto("http://nope.invalid/", wait_until="none")
    finally:
        await conn.close()


async def test_goto_waits_for_load_event(fake_cdp: FakeCDPServer) -> None:
    fake_cdp.set_result("Page.navigate", {"frameId": "f1"})
    page, conn = await _page(fake_cdp)
    try:
        task = asyncio.ensure_future(page.goto("http://127.0.0.1/a", timeout=2.0))
        await asyncio.sleep(0.1)
        assert not task.done()
        await fake_cdp.push_event("Page.loadEventFired", {"timestamp": 1.0})
        out = await asyncio.wait_for(task, timeout=2.0)
        assert out["frame_id"] == "f1"
    finally:
        await conn.close()


async def test_evaluate_returns_value_and_raises_on_exception(fake_cdp: FakeCDPServer) -> None:
    from sevn.browser.page import PageError

    fake_cdp.set_result("Runtime.evaluate", {"result": {"type": "string", "value": "hello"}})
    page, conn = await _page(fake_cdp)
    try:
        assert await page.evaluate("1+1") == "hello"
        fake_cdp.set_result(
            "Runtime.evaluate",
            {"exceptionDetails": {"text": "Uncaught", "exception": {"description": "RefError"}}},
        )
        with pytest.raises(PageError):
            await page.evaluate("boom")
    finally:
        await conn.close()


async def test_screenshot_writes_png(fake_cdp: FakeCDPServer, tmp_path: Path) -> None:
    raw = b"\x89PNG\r\n\x1a\n-fake"
    fake_cdp.set_result("Page.captureScreenshot", {"data": base64.b64encode(raw).decode()})
    page, conn = await _page(fake_cdp)
    try:
        dest = tmp_path / "shots" / "s.png"
        assert await page.screenshot(dest) == str(dest)
        assert dest.read_bytes() == raw
        assert fake_cdp.sent("Page.captureScreenshot")[0]["params"].get("format", "png") == "png"
    finally:
        await conn.close()


async def test_cookies_roundtrip(fake_cdp: FakeCDPServer) -> None:
    fake_cdp.set_result("Network.getAllCookies", {"cookies": [{"name": "sid", "value": "1"}]})
    fake_cdp.set_result("Network.setCookies", {})
    page, conn = await _page(fake_cdp)
    try:
        assert await page.get_cookies() == [{"name": "sid", "value": "1"}]
        assert await page.set_cookies([{"name": "a", "value": "b"}]) == 1
    finally:
        await conn.close()


async def test_dialog_auto_handler_accepts(fake_cdp: FakeCDPServer) -> None:
    page, conn = await _page(fake_cdp)
    try:
        await page.enable_dialog_auto_handler(accept=True)
        await fake_cdp.push_event("Page.javascriptDialogOpening", {"message": "ok?"})
        await asyncio.sleep(0.05)
        handled = fake_cdp.sent("Page.handleJavaScriptDialog")
        assert handled
        assert handled[0]["params"]["accept"] is True
    finally:
        await conn.close()


# --- element -----------------------------------------------------------------


async def test_query_returns_handle_or_none(fake_cdp: FakeCDPServer) -> None:
    from sevn.browser.cdp import CDPConnection, CDPSession
    from sevn.browser.element import Dom, ElementHandle

    fake_cdp.set_result("DOM.getDocument", {"root": {"nodeId": 1}})
    fake_cdp.set_result("DOM.querySelector", {"nodeId": 7})
    conn = await CDPConnection.connect(fake_cdp.ws_url)
    try:
        dom = Dom(CDPSession(conn))
        assert isinstance(await dom.query("#main"), ElementHandle)
        assert fake_cdp.sent("DOM.querySelector")[0]["params"] == {"nodeId": 1, "selector": "#main"}
        fake_cdp.set_result("DOM.querySelector", {"nodeId": 0})
        assert await dom.query("#missing") is None
    finally:
        await conn.close()


async def test_click_dispatches_mouse_events_at_centre(fake_cdp: FakeCDPServer) -> None:
    from sevn.browser.cdp import CDPConnection, CDPSession
    from sevn.browser.element import ElementHandle

    fake_cdp.set_result("DOM.scrollIntoViewIfNeeded", {})
    fake_cdp.set_result("DOM.getBoxModel", {"model": {"content": [0, 0, 10, 0, 10, 10, 0, 10]}})
    fake_cdp.set_result("Input.dispatchMouseEvent", {})
    conn = await CDPConnection.connect(fake_cdp.ws_url)
    try:
        await ElementHandle(CDPSession(conn), node_id=7).click()
        mouse = fake_cdp.sent("Input.dispatchMouseEvent")
        kinds = [m["params"]["type"] for m in mouse]
        assert kinds == ["mouseMoved", "mousePressed", "mouseReleased"]
        assert (mouse[1]["params"]["x"], mouse[1]["params"]["y"]) == (5.0, 5.0)
        assert mouse[1]["params"]["button"] == "left"
    finally:
        await conn.close()


async def test_click_falls_back_to_js_without_box_model(fake_cdp: FakeCDPServer) -> None:
    from sevn.browser.cdp import CDPConnection, CDPSession
    from sevn.browser.element import ElementHandle

    fake_cdp.set_result("DOM.scrollIntoViewIfNeeded", {})
    fake_cdp.set_result("DOM.getBoxModel", {})
    fake_cdp.set_result("DOM.resolveNode", {"object": {"objectId": "o9"}})
    fake_cdp.set_result("Runtime.callFunctionOn", {"result": {"value": None}})
    conn = await CDPConnection.connect(fake_cdp.ws_url)
    try:
        await ElementHandle(CDPSession(conn), node_id=7).click()
        calls = fake_cdp.sent("Runtime.callFunctionOn")
        assert calls
        assert "this.click()" in calls[0]["params"]["functionDeclaration"]
        assert fake_cdp.sent("Input.dispatchMouseEvent") == []
    finally:
        await conn.close()


async def test_type_inserts_text(fake_cdp: FakeCDPServer) -> None:
    from sevn.browser.cdp import CDPConnection, CDPSession
    from sevn.browser.element import ElementHandle

    fake_cdp.set_result("DOM.focus", {})
    fake_cdp.set_result("Input.insertText", {})
    conn = await CDPConnection.connect(fake_cdp.ws_url)
    try:
        await ElementHandle(CDPSession(conn), node_id=7).type("hello")
        assert fake_cdp.sent("DOM.focus")
        assert fake_cdp.sent("Input.insertText")[0]["params"]["text"] == "hello"
    finally:
        await conn.close()


async def test_type_does_not_insert_when_focus_fails(fake_cdp: FakeCDPServer) -> None:
    from sevn.browser.cdp import CDPConnection, CDPSession
    from sevn.browser.element import ElementError, ElementHandle

    fake_cdp.set_result("DOM.focus", {"__error__": {"code": -32000, "message": "no node"}})
    conn = await CDPConnection.connect(fake_cdp.ws_url)
    try:
        with pytest.raises(ElementError, match="focus"):
            await ElementHandle(CDPSession(conn), node_id=7).type("hello")
        assert fake_cdp.sent("Input.insertText") == []
    finally:
        await conn.close()


async def test_press_key_enter_and_unknown_key(fake_cdp: FakeCDPServer) -> None:
    from sevn.browser.cdp import CDPConnection, CDPSession
    from sevn.browser.element import ElementError, ElementHandle

    fake_cdp.set_result("DOM.focus", {})
    fake_cdp.set_result("Input.dispatchKeyEvent", {})
    conn = await CDPConnection.connect(fake_cdp.ws_url)
    try:
        handle = ElementHandle(CDPSession(conn), node_id=7)
        await handle.press_key("Enter")
        keys = fake_cdp.sent("Input.dispatchKeyEvent")
        assert [k["params"]["type"] for k in keys] == ["keyDown", "keyUp"]
        assert keys[0]["params"]["key"] == "Enter"
        with pytest.raises(ElementError):
            await handle.press_key("F13")
    finally:
        await conn.close()


# --- redaction ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "leaked"),
    [
        ("--user-data-dir=/srv/sevn/browser/bot_A/", "/srv/sevn/browser/bot_A/"),
        ("cookies at /srv/sevn/browser/bot_A/Default/Cookies", "Default/Cookies"),
        ("saved /x/Default/Login Data now", "Default/Login"),
        ("form /x/Default/Web Data", "Default/Web"),
    ],
)
def test_redact_browser_credential_paths(text: str, leaked: str) -> None:
    from sevn.browser.redaction import redact_browser_credential_paths

    out = redact_browser_credential_paths(text)
    assert leaked not in out
    assert "<redacted-browser-path>" in out


def test_redact_browser_credential_paths_keeps_plain_text() -> None:
    from sevn.browser.redaction import redact_browser_credential_paths

    assert redact_browser_credential_paths("") == ""
    assert redact_browser_credential_paths("clicked e12 on login") == "clicked e12 on login"


def test_redact_tool_payload_scrubs_profile_dir(tmp_path: Path) -> None:
    from sevn.browser.redaction import redact_browser_tool_payload

    profile = tmp_path / "browser" / "bot_A"
    envelope = {"ok": True, "data": {"profile": str(profile), "cookie": str(profile / "x.db")}}
    out = redact_browser_tool_payload(json.dumps(envelope), profile_dir=profile)
    assert str(profile) not in json.dumps(out)
    assert out["ok"] is True


async def test_page_url_reads_frame_tree_and_fails_closed(fake_cdp: FakeCDPServer) -> None:
    from sevn.browser.cdp import CDPConnection, CDPSession
    from sevn.browser.page import Page, PageError

    conn = await CDPConnection.connect(fake_cdp.ws_url)
    page = Page(CDPSession(conn, "S1", target_id="t1"))
    try:
        fake_cdp.set_result(
            "Page.getFrameTree",
            {"frameTree": {"frame": {"url": "http://127.0.0.1/a"}}},
        )
        assert await page.url() == "http://127.0.0.1/a"
        fake_cdp.set_result("Page.getFrameTree", {"frameTree": {"frame": {}}})
        with pytest.raises(PageError, match="URL is unavailable"):
            await page.url()
        fake_cdp.set_result(
            "Page.getFrameTree",
            {"__error__": {"code": -32000, "message": "frame tree unavailable"}},
        )
        with pytest.raises(PageError, match="URL is unavailable"):
            await page.url()
    finally:
        await conn.close()


async def test_auto_attach_resumes_paused_workers(fake_cdp: FakeCDPServer) -> None:
    from sevn.browser.lifecycle import CDPBrowserSession

    session = await CDPBrowserSession.attach_ws(fake_cdp.ws_url)
    try:
        await fake_cdp.push_event(
            "Target.attachedToTarget",
            {
                "sessionId": "W1",
                "targetInfo": {"targetId": "w1", "type": "worker"},
                "waitingForDebugger": True,
            },
        )
        await asyncio.sleep(0.05)
        sent = fake_cdp.sent("Runtime.runIfWaitingForDebugger")
        assert any(item.get("sessionId") == "W1" for item in sent), sent
        assert "w1" not in session._sessions
    finally:
        await session.disconnect()


async def test_goto_and_reload_timeout_raise_page_error(fake_cdp: FakeCDPServer) -> None:
    from sevn.browser.cdp import CDPConnection, CDPSession
    from sevn.browser.page import Page, PageError

    conn = await CDPConnection.connect(fake_cdp.ws_url)
    page = Page(CDPSession(conn, "S1", target_id="t1"))
    try:
        fake_cdp.set_result("Page.navigate", {"frameId": "f1"})
        with pytest.raises(PageError, match="did not load"):
            await page.goto("http://127.0.0.1/a", timeout=0.05)
        with pytest.raises(PageError, match="did not load"):
            await page.reload(timeout=0.05)
    finally:
        await conn.close()
