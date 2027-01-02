"""Launch, track and stop each bot's Chrome (plan 0060 D1, D2).

:func:`launch` starts Chrome on the bot's dedicated profile with DevTools on a
pipe or an ephemeral 127.0.0.1 port, and returns a :class:`BotBrowser`.
:class:`CDPBrowserSession` turns on flattened auto-attach, so every page (and
popup) gets a ``sessionId`` on the one browser connection; iframes in their own
process attach on demand through :meth:`CDPBrowserSession.session_for`.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import sys
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final
from urllib.parse import urlsplit

import httpx

from sevn.browser.cdp import CDPConnection, CDPError, CDPMessage, CDPSession
from sevn.browser.cdp.protocol import as_list, as_object, as_str
from sevn.browser.chrome import Transport, chrome_args, profile_dir
from sevn.browser.errors import BrowserError
from sevn.browser.page import Page
from sevn.browser.process import (
    Spawned,
    clear_profile_locks,
    log_tail,
    read_devtools_port,
    reap_stale_owner,
    spawn,
    stop_group,
)
from sevn.browser.redaction import redact_browser_credential_paths
from sevn.log import logger

START_TIMEOUT: Final[float] = 30.0
_CLOSE_GRACE: Final[float] = 5.0
_PORT_POLL: Final[float] = 0.05
_LOOPBACK: Final[frozenset[str]] = frozenset({"127.0.0.1", "localhost", "::1"})
_TARGET_TYPES: Final[frozenset[str]] = frozenset({"page", "iframe"})


def fetch_browser_ws_url(cdp_url: str, *, timeout: float = 5.0) -> str:
    """The browser ``webSocketDebuggerUrl`` from a loopback ``/json/version``."""
    parts = urlsplit(cdp_url)
    if parts.scheme != "http" or parts.hostname not in _LOOPBACK:
        raise RuntimeError("a CDP endpoint must be http on a loopback address")
    version_url = f"{cdp_url.rstrip('/')}/json/version"
    try:
        # Scheme and host are checked above: http on loopback only.
        response = httpx.get(version_url, timeout=timeout)
        response.raise_for_status()
        raw = response.text
    except (httpx.HTTPError, OSError, ValueError) as exc:
        raise RuntimeError(f"CDP endpoint not reachable: {version_url} ({exc})") from exc
    try:
        data: object = json.loads(raw)
    except ValueError as exc:
        raise RuntimeError(f"invalid /json/version payload from {version_url}") from exc
    ws_url = as_str(as_object(data).get("webSocketDebuggerUrl")).strip()
    if not ws_url:
        raise RuntimeError(f"no webSocketDebuggerUrl in /json/version from {cdp_url}")
    return ws_url


def _tab_row(info: CDPMessage, *, active_id: str | None) -> dict[str, object]:
    target_id = as_str(info.get("targetId"))
    return {
        "target_id": target_id,
        "url": as_str(info.get("url")),
        "title": as_str(info.get("title")),
        "active": bool(target_id) and target_id == active_id,
    }


class CDPBrowserSession:
    """The browser target plus one :class:`CDPSession` per attached page or iframe."""

    def __init__(self, connection: CDPConnection) -> None:
        self._conn = connection
        self._sessions: dict[str, CDPSession] = {}
        self._by_session_id: dict[str, CDPSession] = {}
        self._disposers: list[Callable[[], None]] = []

    @property
    def connection(self) -> CDPConnection:
        return self._conn

    @classmethod
    async def attach_ws(cls, ws_url: str) -> CDPBrowserSession:
        """Connect to a browser WebSocket and start tracking its targets."""
        return await cls.track(await CDPConnection.connect(ws_url))

    @classmethod
    async def track(cls, connection: CDPConnection) -> CDPBrowserSession:
        """Track targets on an open connection (flattened auto-attach)."""
        session = cls(connection)
        await session._start()
        return session

    async def _start(self) -> None:
        self._disposers = [
            self._conn.on("Target.attachedToTarget", self._on_attached),
            self._conn.on("Target.detachedFromTarget", self._on_detached),
        ]
        with contextlib.suppress(CDPError):
            await self._conn.send("Target.setDiscoverTargets", {"discover": True})
        with contextlib.suppress(CDPError):
            await self._conn.send(
                "Target.setAutoAttach",
                {"autoAttach": True, "flatten": True, "waitForDebuggerOnStart": True},
            )

    def _on_attached(self, message: CDPMessage) -> Awaitable[None] | None:
        params = as_object(message.get("params"))
        session_id = as_str(params.get("sessionId"))
        info = as_object(params.get("targetInfo"))
        target_id = as_str(info.get("targetId"))
        kind = info.get("type")
        if not session_id or not target_id:
            return None
        session = CDPSession(self._conn, session_id, target_id=target_id)
        if kind is not None and kind not in _TARGET_TYPES:
            # Workers and other targets are not stored for page tools, but a paused
            # one must still resume or the page that owns it stalls.
            if params.get("waitingForDebugger") is True:
                return _resume(session)
            return None
        self._remember(session)
        if params.get("waitingForDebugger") is True:
            # New targets start paused (``waitForDebuggerOnStart``) so none of their
            # events is missed; resume once the session is known.
            return _resume(session)
        return None

    def _on_detached(self, message: CDPMessage) -> None:
        session_id = as_str(as_object(message.get("params")).get("sessionId"))
        session = self._by_session_id.pop(session_id, None)
        if session is not None and session.target_id:
            self._sessions.pop(session.target_id, None)

    def _remember(self, session: CDPSession) -> None:
        if session.target_id and session.session_id:
            self._sessions[session.target_id] = session
            self._by_session_id[session.session_id] = session

    async def get_targets(self) -> list[CDPMessage]:
        result = await self._conn.send("Target.getTargets")
        return [as_object(item) for item in as_list(result.get("targetInfos"))]

    async def page_targets(self) -> list[CDPMessage]:
        return [item for item in await self.get_targets() if item.get("type") == "page"]

    async def list_tabs(self, *, active_id: str | None = None) -> list[dict[str, object]]:
        return [_tab_row(item, active_id=active_id) for item in await self.page_targets()]

    async def open_tab(self, url: str = "about:blank") -> dict[str, object]:
        destination = url.strip() or "about:blank"
        result = await self._conn.send("Target.createTarget", {"url": destination})
        target_id = as_str(result.get("targetId"))
        if not target_id:
            raise RuntimeError("Target.createTarget returned no targetId")
        return {"target_id": target_id, "url": destination, "title": "", "active": False}

    async def close_tab(self, target_id: str) -> dict[str, object]:
        result = await self._conn.send("Target.closeTarget", {"targetId": target_id})
        session = self._sessions.pop(target_id, None)
        if session is not None and session.session_id:
            self._by_session_id.pop(session.session_id, None)
        return {"target_id": target_id, "closed": bool(result.get("success", True))}

    async def activate_tab(self, target_id: str) -> dict[str, object]:
        await self._conn.send("Target.activateTarget", {"targetId": target_id})
        return {"target_id": target_id, "active": True}

    async def session_for(self, target_id: str) -> CDPSession:
        """The target's session: the auto-attached one, or a new flattened attach."""
        existing = self._sessions.get(target_id)
        if existing is not None:
            return existing
        result = await self._conn.send(
            "Target.attachToTarget", {"targetId": target_id, "flatten": True}
        )
        session_id = as_str(result.get("sessionId"))
        if not session_id:
            raise RuntimeError(f"Target.attachToTarget returned no sessionId for {target_id}")
        session = CDPSession(self._conn, session_id, target_id=target_id)
        self._remember(session)
        return session

    async def disconnect(self) -> None:
        for dispose in self._disposers:
            dispose()
        self._disposers = []
        self._sessions.clear()
        self._by_session_id.clear()
        await self._conn.close()


async def _resume(session: CDPSession) -> None:
    with contextlib.suppress(CDPError, RuntimeError, TimeoutError):
        await session.send("Runtime.runIfWaitingForDebugger")


@dataclass(eq=False)
class BotBrowser:
    """One bot's running Chrome."""

    bot_id: str
    profile: Path
    transport: Transport
    session: CDPBrowserSession
    _spawned: Spawned
    debug_port: int | None = None
    _pages: dict[str, Page] = field(default_factory=dict[str, Page])
    _closed: bool = False

    @property
    def pid(self) -> int:
        return self._spawned.process.pid

    @property
    def closed(self) -> bool:
        return self._closed or self.session.connection.closed

    async def page(self) -> Page:
        """The first open tab, or a new blank one."""
        targets = await self.session.page_targets()
        if targets:
            return await self.page_for(as_str(targets[0].get("targetId")))
        opened = await self.session.open_tab("about:blank")
        return await self.page_for(str(opened["target_id"]))

    async def page_for(self, target_id: str) -> Page:
        session = await self.session.session_for(target_id)
        page = self._pages.get(target_id)
        if page is None or page.session is not session:
            page = Page(session)
            self._pages[target_id] = page
        return page

    async def close(self) -> None:
        """Close Chrome gracefully (cookies are flushed), then stop what is left."""
        if self._closed:
            return
        self._closed = True
        if _running.get(self.bot_id) is self:
            del _running[self.bot_id]
        conn = self.session.connection
        if not conn.closed:
            with contextlib.suppress(CDPError, RuntimeError, TimeoutError):
                await conn.send("Browser.close", timeout=2.0)
        await self.session.disconnect()
        await stop_group(self._spawned.process, grace=_CLOSE_GRACE)
        await asyncio.to_thread(clear_profile_locks, self.profile)
        logger.info("browser closed for {bot_id}", bot_id=self.bot_id)


_running: dict[str, BotBrowser] = {}


def running(bot_id: str) -> BotBrowser | None:
    """The bot's live browser, if one is running in this host."""
    browser = _running.get(bot_id)
    return browser if browser is not None and not browser.closed else None


async def close_all() -> None:
    """Close every bot browser (host shutdown, tests)."""
    for browser in list(_running.values()):
        await browser.close()


async def launch(
    bot_id: str,
    *,
    chrome_path: Path,
    headless: bool,
    transport: Transport = "pipe",
    extra_args: Sequence[str] = (),
    start_timeout: float = START_TIMEOUT,
) -> BotBrowser:
    """Start Chrome on the bot's profile and connect to it.

    Raises ``BrowserError("chrome_not_found")`` for a missing binary and
    ``BrowserError("chrome_start_failed")`` when Chrome dies or never opens DevTools;
    a failed start leaves no process behind.
    """
    profile = profile_dir(bot_id)
    chrome = await asyncio.to_thread(Path(chrome_path).expanduser)
    if not await asyncio.to_thread(_executable, chrome):
        raise BrowserError("chrome_not_found", f"no Chrome executable at {chrome}")
    previous = _running.pop(bot_id, None)
    if previous is not None:
        await previous.close()
    await asyncio.to_thread(_make_profile, profile)
    await reap_stale_owner(profile)
    argv = [
        str(chrome),
        *chrome_args(
            profile=profile,
            transport=transport,
            headless=headless,
            environ=dict(os.environ),
            platform=sys.platform,
        ),
        *extra_args,
        "about:blank",
    ]
    log_path = profile.parent / f"{bot_id}.chrome.log"
    spawned = await spawn(argv, transport=transport, profile=profile, log_path=log_path)
    try:
        conn, port = await asyncio.wait_for(
            _connect(spawned, profile, transport), timeout=start_timeout
        )
    except BaseException as exc:
        await stop_group(spawned.process, grace=0)
        await asyncio.to_thread(clear_profile_locks, profile)
        if isinstance(exc, asyncio.CancelledError):
            raise
        raise BrowserError(
            "chrome_start_failed", await _start_failure(exc, spawned, log_path)
        ) from exc
    try:
        session = await CDPBrowserSession.track(conn)
    except BaseException as exc:
        await conn.close()
        await stop_group(spawned.process, grace=0)
        await asyncio.to_thread(clear_profile_locks, profile)
        if isinstance(exc, asyncio.CancelledError):
            raise
        raise BrowserError(
            "chrome_start_failed", await _start_failure(exc, spawned, log_path)
        ) from exc
    browser = BotBrowser(
        bot_id=bot_id,
        profile=profile,
        transport=transport,
        session=session,
        _spawned=spawned,
        debug_port=port,
    )
    _running[bot_id] = browser
    logger.info(
        "browser started for {bot_id} (pid {pid}, {transport})",
        bot_id=bot_id,
        pid=browser.pid,
        transport=transport,
    )
    return browser


async def _connect(
    spawned: Spawned, profile: Path, transport: Transport
) -> tuple[CDPConnection, int | None]:
    exited = asyncio.ensure_future(spawned.process.wait())
    try:
        if transport == "pipe":
            return await _connect_pipe(spawned, exited), None
        while (found := await asyncio.to_thread(read_devtools_port, profile)) is None:
            if exited.done():
                raise RuntimeError("Chrome exited before it opened a DevTools port")
            await asyncio.sleep(_PORT_POLL)
        port, path = found
        return await CDPConnection.connect(f"ws://127.0.0.1:{port}{path}"), port
    finally:
        if not exited.done():
            exited.cancel()


async def _connect_pipe(spawned: Spawned, exited: asyncio.Future[int]) -> CDPConnection:
    if spawned.reader is None or spawned.writer is None:
        raise RuntimeError("Chrome was started without a DevTools pipe")
    conn = CDPConnection.over_pipe(spawned.reader, spawned.writer)
    probe = asyncio.ensure_future(conn.send("Browser.getVersion"))
    try:
        await asyncio.wait({probe, exited}, return_when=asyncio.FIRST_COMPLETED)
        if not probe.done():
            raise RuntimeError("Chrome exited before DevTools answered")
        probe.result()
    except BaseException:
        probe.cancel()
        with contextlib.suppress(asyncio.CancelledError, RuntimeError, CDPError, TimeoutError):
            await probe
        await conn.close()
        raise
    return conn


async def _start_failure(exc: BaseException, spawned: Spawned, log_path: Path) -> str:
    code = spawned.process.returncode
    if isinstance(exc, TimeoutError):
        reason = "Chrome did not open DevTools in time"
    elif code is not None:
        reason = f"Chrome exited during start (exit code {code})"
    else:
        reason = f"Chrome did not start: {exc}"
    tail = redact_browser_credential_paths(await asyncio.to_thread(log_tail, log_path))
    return f"{reason}: {tail}" if tail else reason


def _executable(path: Path) -> bool:
    return path.is_file() and os.access(path, os.X_OK)


def _make_profile(path: Path) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)


__all__ = [
    "START_TIMEOUT",
    "BotBrowser",
    "CDPBrowserSession",
    "close_all",
    "fetch_browser_ws_url",
    "launch",
    "running",
]
