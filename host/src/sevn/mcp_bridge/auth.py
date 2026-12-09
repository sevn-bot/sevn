"""Loopback HTTP bearer authorization tied to a single runtime session."""

import secrets
from time import monotonic

from starlette.datastructures import Headers
from starlette.responses import Response
from starlette.types import ASGIApp, Receive, Scope, Send

_SESSION_TTL = 3600


class SessionBearer:
    def __init__(self) -> None:
        self.value = secrets.token_urlsafe(32)
        self._expires = monotonic() + _SESSION_TTL

    def close(self) -> None:
        self._expires = 0

    def accepts(self, presented: str) -> bool:
        scheme, _, value = presented.partition(" ")
        return (
            scheme.lower() == "bearer"
            and monotonic() < self._expires
            and secrets.compare_digest(value.encode(), self.value.encode())
        )

    def guard(self, app: ASGIApp) -> ASGIApp:
        async def guarded(scope: Scope, receive: Receive, send: Send) -> None:
            if scope["type"] == "http" and not self.accepts(
                Headers(scope=scope).get("authorization", "")
            ):
                await Response(status_code=401, headers={"WWW-Authenticate": "Bearer"})(
                    scope, receive, send
                )
                return
            await app(scope, receive, send)

        return guarded
