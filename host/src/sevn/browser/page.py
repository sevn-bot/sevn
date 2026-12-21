"""Page primitives over one page session: navigate, evaluate, screenshot, cookies.

Element interaction lives in :mod:`sevn.browser.element`; the accessibility
snapshot in :mod:`sevn.browser.snapshot`.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import time
from pathlib import Path
from typing import Final, Literal

from sevn.browser.cdp import CDPError, CDPMessage, CDPSession
from sevn.browser.cdp.protocol import as_list, as_object, as_str

NAV_TIMEOUT: Final[float] = 30.0
_WAIT_TIMEOUT: Final[float] = 15.0
_WAIT_POLL: Final[float] = 0.2

type WaitUntil = Literal["load", "none"]


class PageError(RuntimeError):
    """A navigation or JavaScript evaluation failed."""


def _write_png(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


class Page:
    """Everyday automation over one attached page session."""

    def __init__(self, session: CDPSession) -> None:
        self._session = session

    @property
    def session(self) -> CDPSession:
        return self._session

    @property
    def target_id(self) -> str | None:
        return self._session.target_id

    async def _ensure_domains(self) -> None:
        for domain in ("Page", "Runtime", "DOM"):
            with contextlib.suppress(CDPError):
                await self._session.enable(domain)

    async def goto(
        self,
        url: str,
        *,
        wait_until: WaitUntil = "load",
        timeout: float = NAV_TIMEOUT,  # noqa: ASYNC109 — the navigation deadline
    ) -> dict[str, object]:
        """Navigate and, by default, wait for the load event."""
        await self._ensure_domains()
        loaded: asyncio.Task[CDPMessage] | None = None
        if wait_until == "load":
            # Listen before navigating so a fast load is not missed.
            loaded = asyncio.ensure_future(
                self._session.wait_for("Page.loadEventFired", timeout=timeout)
            )
        try:
            try:
                result = await self._session.send("Page.navigate", {"url": url}, timeout=timeout)
            except CDPError as exc:
                raise PageError(f"navigate failed: {exc}") from exc
            error_text = as_str(result.get("errorText"))
            if error_text:
                raise PageError(f"navigation error: {error_text}")
            if loaded is not None:
                try:
                    await loaded
                except TimeoutError as exc:
                    raise PageError(f"navigation did not load within {timeout:g}s") from exc
        finally:
            if loaded is not None and not loaded.done():
                loaded.cancel()
                with contextlib.suppress(asyncio.CancelledError, TimeoutError, RuntimeError):
                    await loaded
        return {"url": url, "frame_id": result.get("frameId")}

    async def reload(self, *, timeout: float = NAV_TIMEOUT) -> None:  # noqa: ASYNC109
        await self._ensure_domains()
        loaded = asyncio.ensure_future(
            self._session.wait_for("Page.loadEventFired", timeout=timeout)
        )
        try:
            await self._session.send("Page.reload", {})
            try:
                await loaded
            except TimeoutError as exc:
                raise PageError(f"reload did not load within {timeout:g}s") from exc
        finally:
            if not loaded.done():
                loaded.cancel()
                with contextlib.suppress(asyncio.CancelledError, TimeoutError, RuntimeError):
                    await loaded

    async def evaluate(self, expression: str, *, return_by_value: bool = True) -> object:
        """Run ``expression`` in the page; raise :class:`PageError` on a thrown exception."""
        await self._ensure_domains()
        result = await self._session.send(
            "Runtime.evaluate",
            {"expression": expression, "returnByValue": return_by_value, "awaitPromise": True},
        )
        details = as_object(result.get("exceptionDetails"))
        if details:
            text = as_str(details.get("text")) or "evaluation error"
            thrown = as_object(details.get("exception"))
            description = as_str(thrown.get("description")) or str(thrown.get("value") or "")
            raise PageError(f"{text}: {description}".strip(": "))
        remote = as_object(result.get("result"))
        return remote.get("value") if return_by_value else remote

    async def url(self) -> str:
        try:
            tree = await self._session.send("Page.getFrameTree")
        except CDPError as exc:
            raise PageError("the page URL is unavailable") from exc
        frame = as_object(as_object(tree.get("frameTree")).get("frame"))
        value = as_str(frame.get("url"))
        if not value:
            raise PageError("the page URL is unavailable")
        return value

    async def title(self) -> str:
        with contextlib.suppress(PageError, CDPError):
            return str(await self.evaluate("document.title") or "")
        return ""

    async def loader_id(self) -> str:
        """The main frame's current loader id; it changes on every navigation."""
        tree = await self._session.send("Page.getFrameTree")
        frame = as_object(as_object(tree.get("frameTree")).get("frame"))
        return as_str(frame.get("loaderId"))

    async def wait_for(
        self,
        selector: str,
        *,
        timeout: float = _WAIT_TIMEOUT,  # noqa: ASYNC109 — the polling deadline
    ) -> bool:
        """Poll until ``selector`` matches an element, or ``timeout`` passes."""
        expression = f"!!document.querySelector({selector!r})"
        deadline = time.monotonic() + max(0.1, timeout)
        while time.monotonic() < deadline:
            with contextlib.suppress(PageError, CDPError):
                if bool(await self.evaluate(expression)):
                    return True
            await asyncio.sleep(_WAIT_POLL)
        return False

    async def screenshot_bytes(self, *, full_page: bool = False) -> bytes:
        """A PNG of the viewport (or the whole page)."""
        await self._ensure_domains()
        params: CDPMessage = {"format": "png", "captureBeyondViewport": full_page}
        if full_page:
            metrics = await self._session.send("Page.getLayoutMetrics", {})
            size = as_object(metrics.get("cssContentSize") or metrics.get("contentSize"))
            if size:
                params["clip"] = {
                    "x": 0,
                    "y": 0,
                    "width": size.get("width", 0),
                    "height": size.get("height", 0),
                    "scale": 1,
                }
        result = await self._session.send("Page.captureScreenshot", params)
        data = as_str(result.get("data"))
        if not data:
            raise PageError("captureScreenshot returned no data")
        return base64.b64decode(data)

    async def screenshot(self, path: Path, *, full_page: bool = False) -> str:
        """Write a PNG to ``path`` and return the path."""
        data = await self.screenshot_bytes(full_page=full_page)
        await asyncio.to_thread(_write_png, path, data)
        return str(path)

    async def get_cookies(self) -> list[CDPMessage]:
        with contextlib.suppress(CDPError):
            await self._session.enable("Network")
        result = await self._session.send("Network.getAllCookies", {})
        return [as_object(item) for item in as_list(result.get("cookies")) if as_object(item)]

    async def set_cookies(self, cookies: list[CDPMessage]) -> int:
        with contextlib.suppress(CDPError):
            await self._session.enable("Network")
        await self._session.send("Network.setCookies", {"cookies": list(cookies)})
        return len(cookies)

    async def enable_dialog_auto_handler(
        self, *, accept: bool = True, prompt_text: str = ""
    ) -> None:
        """Answer every JavaScript dialog so it never blocks the page."""
        await self._session.enable("Page")

        async def handle(_message: CDPMessage) -> None:
            with contextlib.suppress(CDPError, RuntimeError):
                await self._session.send(
                    "Page.handleJavaScriptDialog", {"accept": accept, "promptText": prompt_text}
                )

        self._session.on("Page.javascriptDialogOpening", handle)


__all__ = ["NAV_TIMEOUT", "Page", "PageError", "WaitUntil"]
