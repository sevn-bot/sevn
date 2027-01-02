"""A ``sessionId``-bound view over one shared :class:`CDPConnection`.

``await session.send("Page.navigate", {...})`` routes to one attached target without
threading the session id through every call. The browser-level session has
``session_id is None``.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from sevn.browser.cdp.connection import DEFAULT_TIMEOUT, CDPConnection, EventCallback
from sevn.browser.cdp.protocol import CDPMessage


class CDPSession:
    """Commands and events for one target session on a shared connection."""

    def __init__(
        self,
        connection: CDPConnection,
        session_id: str | None = None,
        *,
        target_id: str | None = None,
    ) -> None:
        self._conn = connection
        self._session_id = session_id
        self._target_id = target_id
        self._enabled: set[str] = set()

    @property
    def connection(self) -> CDPConnection:
        return self._conn

    @property
    def session_id(self) -> str | None:
        return self._session_id

    @property
    def target_id(self) -> str | None:
        return self._target_id

    async def send(
        self,
        method: str,
        params: CDPMessage | None = None,
        *,
        timeout: float = DEFAULT_TIMEOUT,  # noqa: ASYNC109 — per-command CDP deadline
    ) -> CDPMessage:
        """Send one command on this session and return its ``result``."""
        return await self._conn.send(method, params, session_id=self._session_id, timeout=timeout)

    async def enable(self, domain: str, params: CDPMessage | None = None) -> None:
        """``<domain>.enable`` once per session."""
        if domain in self._enabled:
            return
        await self.send(f"{domain}.enable", params)
        self._enabled.add(domain)

    async def wait_for(
        self,
        method: str,
        *,
        predicate: Callable[[CDPMessage], bool] | None = None,
        timeout: float = DEFAULT_TIMEOUT,  # noqa: ASYNC109 — per-command CDP deadline
    ) -> CDPMessage:
        """The next ``method`` event on this session."""
        return await self._conn.wait_for(
            method, predicate=predicate, timeout=timeout, session_id=self._session_id
        )

    def on(self, method: str, callback: EventCallback) -> Callable[[], None]:
        """Listen for ``method`` events from this session only. Returns a disposer."""
        sid = self._session_id

        def scoped(message: CDPMessage) -> Awaitable[None] | None:
            if sid is not None and message.get("sessionId") != sid:
                return None
            return callback(message)

        return self._conn.on(method, scoped)


__all__ = ["CDPSession"]
