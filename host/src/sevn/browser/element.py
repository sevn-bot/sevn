"""Element handles: query, click, type and press keys with synthetic CDP input.

A handle points at a DOM node by ``nodeId`` (from ``DOM.querySelector``),
``backendNodeId`` (from the accessibility snapshot) or a remote ``objectId``.
Clicks dispatch real mouse events at the node's centre, so pages see trusted
input; a node without a box model falls back to ``element.click()``.
"""

from __future__ import annotations

import contextlib
from typing import Final

from sevn.browser.cdp import CDPError, CDPMessage, CDPSession
from sevn.browser.cdp.protocol import as_int, as_list, as_object, as_str


class ElementError(RuntimeError):
    """An element could not be resolved or acted on."""


def _key(key: str, code: str, vk: int, text: str | None = None) -> CDPMessage:
    spec: CDPMessage = {"key": key, "code": code, "windowsVirtualKeyCode": vk}
    if text is not None:
        spec["text"] = text
    return spec


KEYS: Final[dict[str, CDPMessage]] = {
    "Enter": _key("Enter", "Enter", 13, "\r"),
    "Tab": _key("Tab", "Tab", 9),
    "Backspace": _key("Backspace", "Backspace", 8),
    "Delete": _key("Delete", "Delete", 46),
    "Escape": _key("Escape", "Escape", 27),
    "Space": _key(" ", "Space", 32, " "),
    "ArrowDown": _key("ArrowDown", "ArrowDown", 40),
    "ArrowUp": _key("ArrowUp", "ArrowUp", 38),
    "ArrowLeft": _key("ArrowLeft", "ArrowLeft", 37),
    "ArrowRight": _key("ArrowRight", "ArrowRight", 39),
    "Home": _key("Home", "Home", 36),
    "End": _key("End", "End", 35),
    "PageUp": _key("PageUp", "PageUp", 33),
    "PageDown": _key("PageDown", "PageDown", 34),
}


async def dispatch_key(session: CDPSession, key: str) -> None:
    """Press and release one named key (see :data:`KEYS`) on the focused element."""
    spec = KEYS.get(key)
    if spec is None:
        raise ElementError(f"unsupported key: {key!r}")
    await session.send("Input.dispatchKeyEvent", {"type": "keyDown", **spec})
    await session.send("Input.dispatchKeyEvent", {"type": "keyUp", **spec})


def _quad_center(quad: list[float]) -> tuple[float, float]:
    xs = quad[0::2]
    ys = quad[1::2]
    return sum(xs) / len(xs), sum(ys) / len(ys)


class ElementHandle:
    """One DOM node on a page session."""

    def __init__(
        self,
        session: CDPSession,
        *,
        node_id: int | None = None,
        backend_node_id: int | None = None,
        object_id: str | None = None,
    ) -> None:
        self._session = session
        self._node_id = node_id
        self._backend_node_id = backend_node_id
        self._object_id = object_id

    async def _node(self) -> CDPMessage:
        """The DOM method parameter that names this node."""
        if self._node_id is not None:
            return {"nodeId": self._node_id}
        if self._backend_node_id is not None:
            return {"backendNodeId": self._backend_node_id}
        if self._object_id is not None:
            result = await self._session.send("DOM.requestNode", {"objectId": self._object_id})
            node_id = as_int(result.get("nodeId"))
            if node_id:
                self._node_id = node_id
                return {"nodeId": node_id}
        raise ElementError("element has no resolvable node")

    async def _resolve_object_id(self) -> str:
        if self._object_id is not None:
            return self._object_id
        result = await self._session.send("DOM.resolveNode", await self._node())
        object_id = as_str(as_object(result.get("object")).get("objectId"))
        if not object_id:
            raise ElementError("element has no resolvable objectId")
        self._object_id = object_id
        return object_id

    async def _call_js(self, function_declaration: str, *args: object) -> object:
        object_id = await self._resolve_object_id()
        result = await self._session.send(
            "Runtime.callFunctionOn",
            {
                "objectId": object_id,
                "functionDeclaration": function_declaration,
                "arguments": [{"value": arg} for arg in args],
                "returnByValue": True,
                "awaitPromise": True,
            },
        )
        return as_object(result.get("result")).get("value")

    async def scroll_into_view(self) -> None:
        node = await self._node()
        with contextlib.suppress(CDPError):
            await self._session.send("DOM.scrollIntoViewIfNeeded", node)

    async def center(self) -> tuple[float, float]:
        node = await self._node()
        try:
            result = await self._session.send("DOM.getBoxModel", node)
        except CDPError as exc:
            raise ElementError(f"no box model: {exc}") from exc
        quad = as_list(as_object(result.get("model")).get("content"))
        numbers = [float(item) for item in quad[:8] if isinstance(item, int | float)]
        if len(numbers) < 8:
            raise ElementError("element has no content quad")
        return _quad_center(numbers)

    async def focus(self) -> None:
        node = await self._node()
        try:
            await self._session.send("DOM.focus", node)
        except CDPError as exc:
            raise ElementError(f"could not focus the element: {exc}") from exc

    async def click(self) -> None:
        """Left-click the node's centre with trusted mouse events."""
        await self.scroll_into_view()
        try:
            x, y = await self.center()
        except ElementError:
            await self._call_js("function() { this.click(); }")
            return
        await self._session.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y})
        for event in ("mousePressed", "mouseReleased"):
            await self._session.send(
                "Input.dispatchMouseEvent",
                {"type": event, "x": x, "y": y, "button": "left", "clickCount": 1},
            )

    async def hover(self) -> None:
        await self.scroll_into_view()
        x, y = await self.center()
        await self._session.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y})

    async def type(self, text: str) -> None:
        """Focus the node and insert ``text`` as if typed."""
        await self.focus()
        await self._session.send("Input.insertText", {"text": text})

    async def press_key(self, key: str) -> None:
        """Focus the node and press one named key."""
        if key not in KEYS:
            raise ElementError(f"unsupported key: {key!r}")
        await self.focus()
        await dispatch_key(self._session, key)

    async def text(self) -> str:
        return str(await self._call_js("function() { return this.innerText || ''; }") or "")


class Dom:
    """Selector queries on a page session."""

    def __init__(self, session: CDPSession) -> None:
        self._session = session

    async def _root_node_id(self) -> int:
        with contextlib.suppress(CDPError):
            await self._session.enable("DOM")
        result = await self._session.send("DOM.getDocument", {"depth": 0})
        node_id = as_int(as_object(result.get("root")).get("nodeId"))
        if node_id is None:
            raise ElementError("no document root nodeId")
        return node_id

    async def query(self, selector: str) -> ElementHandle | None:
        root = await self._root_node_id()
        result = await self._session.send(
            "DOM.querySelector", {"nodeId": root, "selector": selector}
        )
        node_id = as_int(result.get("nodeId"))
        return ElementHandle(self._session, node_id=node_id) if node_id else None

    async def query_all(self, selector: str) -> list[ElementHandle]:
        root = await self._root_node_id()
        result = await self._session.send(
            "DOM.querySelectorAll", {"nodeId": root, "selector": selector}
        )
        return [
            ElementHandle(self._session, node_id=node_id)
            for item in as_list(result.get("nodeIds"))
            if (node_id := as_int(item))
        ]


__all__ = ["KEYS", "Dom", "ElementError", "ElementHandle", "dispatch_key"]
