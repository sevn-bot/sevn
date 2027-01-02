"""In-process Chrome DevTools Protocol server for engine unit tests (plan 0060 W1).

Ported from the legacy engine's test conftest: a loopback ``websockets`` server
that answers id-correlated commands (scripted per method) and pushes events with
or without ``sessionId``. No real Chrome runs.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import websockets

type Responder = Callable[[dict[str, Any]], dict[str, Any]]


class FakeCDPServer:
    """Scripts CDP replies; ``received`` keeps every request in arrival order."""

    def __init__(self) -> None:
        self._server: Any = None
        self._clients: set[Any] = set()
        self._responders: dict[str, Responder] = {}
        self.received: list[dict[str, Any]] = []
        self.host = "127.0.0.1"
        self.port = 0

    @property
    def ws_url(self) -> str:
        return f"ws://{self.host}:{self.port}/devtools/browser/fake"

    def on_command(self, method: str, responder: Responder) -> None:
        """``responder(request) -> result``. A result with ``__error__`` becomes an error."""
        self._responders[method] = responder

    def set_result(self, method: str, result: dict[str, Any]) -> None:
        self._responders[method] = lambda _message: result

    def hold(self, method: str) -> None:
        """Record requests for ``method`` but never answer them."""
        self._responders[method] = lambda _message: {"__hold__": True}

    def sent(self, method: str) -> list[dict[str, Any]]:
        """Requests the client sent for ``method``."""
        return [item for item in self.received if item.get("method") == method]

    async def push_event(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        session_id: str | None = None,
    ) -> None:
        message: dict[str, Any] = {"method": method, "params": params or {}}
        if session_id is not None:
            message["sessionId"] = session_id
        data = json.dumps(message)
        for client in list(self._clients):
            await client.send(data)

    async def _handler(self, websocket: Any) -> None:
        self._clients.add(websocket)
        try:
            async for raw in websocket:
                message = json.loads(raw)
                self.received.append(message)
                responder = self._responders.get(str(message.get("method", "")))
                result = responder(message) if responder is not None else {}
                if isinstance(result, dict) and result.get("__hold__"):
                    continue
                reply: dict[str, Any] = {"id": message["id"], "result": result}
                if isinstance(result, dict) and "__error__" in result:
                    reply = {"id": message["id"], "error": result["__error__"]}
                if message.get("sessionId"):
                    reply["sessionId"] = message["sessionId"]
                await websocket.send(json.dumps(reply))
        except websockets.ConnectionClosed:
            pass
        finally:
            self._clients.discard(websocket)

    async def start(self) -> None:
        self._server = await websockets.serve(self._handler, self.host, 0)
        sock = next(iter(self._server.sockets))
        self.port = int(sock.getsockname()[1])

    async def stop(self) -> None:
        for client in list(self._clients):
            await client.close()
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
