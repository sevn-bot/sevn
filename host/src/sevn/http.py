"""Loopback HTTP: health, login cookie, WebSocket, and the static SPA (D7-D9, D19)."""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import ipaddress
import os
import secrets
import socket
import stat
import webbrowser
from collections.abc import AsyncGenerator, Awaitable, Callable, Generator, Mapping
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import cast
from urllib.parse import urlsplit

import uvicorn
from fastapi import FastAPI, Request
from starlette.datastructures import Headers
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse, PlainTextResponse, RedirectResponse, Response
from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp, Receive, Scope, Send
from starlette.websockets import WebSocket

import sevn.api.activity as activity_api
import sevn.api.agents as agent_api
import sevn.api.bots as bot_api
import sevn.api.browser as browser_api
import sevn.api.control as control_api
import sevn.api.device_grants as device_grant_api
import sevn.api.device_uploads as device_upload_api
import sevn.api.devices as device_api
import sevn.api.evals as evals_api
import sevn.api.files as files_api
import sevn.api.fleet as fleet_api
import sevn.api.link as link_api
import sevn.api.mcp as mcp_api
import sevn.api.memories as memory_api
import sevn.api.messages as message_api
import sevn.api.models as model_api
import sevn.api.pairing as pairing_api
import sevn.api.pending as pending_api
import sevn.api.push as push_api
import sevn.api.routines as routine_api
import sevn.api.screen as screen_api
import sevn.api.shares as share_api
import sevn.api.skills as skill_api
import sevn.api.voice as voice_api
import sevn.evals.online as online_evals
import sevn.sandbox.policy as sandbox_policy
import sevn.system as system
from sevn import __version__, control
from sevn.api.hooks import hooks_router
from sevn.browser.lifecycle import close_all as close_browsers
from sevn.computer.gateway import close_computer
from sevn.computer.screen import close_orphaned_sessions
from sevn.config import HttpSettings, Settings
from sevn.contracts.errors import ProtocolError
from sevn.domain.agents import expire_agents
from sevn.domain.errors import DomainError
from sevn.domain.shares import shared_snapshot
from sevn.evals.report import prune as prune_eval_runs
from sevn.genui.mcp_apps import APP_FRAME, APP_HEADERS, app_attachment
from sevn.identity import HostIdentity, load_or_create
from sevn.log import logger
from sevn.mcp import oauth as mcp_oauth
from sevn.observability import metrics as host_metrics
from sevn.observability.setup import (
    ObservabilityHandle,
    choose_exporter,
    instrument_fastapi,
    setup,
    uninstrument_fastapi,
)
from sevn.paths import Paths
from sevn.protocol.hub import Hub
from sevn.protocol.session import Session
from sevn.routines.scheduler import Scheduler, recover_interrupted
from sevn.runtime.recovery import recover
from sevn.runtime.worker import Worker, bind
from sevn.secrets.backends import open_backend
from sevn.secrets.registry import register
from sevn.store.db import upgrade
from sevn.store.oplog import OpLog
from sevn.store.outbox import Outbox
from sevn.tools.bots import recover_peer_replies, set_fanout_clock
from sevn.transports import link as link_transport
from sevn.transports.link import LinkError, LinkSupervisor
from sevn.transports.ws import WsConnection

# Importing these modules registers their protocol methods.
_ONLINE_EVALS_DRAIN_S = 5.0
_REGISTERED = (
    activity_api.read_history,
    files_api.list_files,
    files_api.read_file,
    system.system_info,
    system.system_ping,
    link_api.link_offer,
    link_api.link_candidate,
    link_api.link_close,
    system.sync_since,
    sandbox_policy.set_sandbox_mode,
    bot_api.bots_create,
    bot_api.bots_list,
    bot_api.bots_get,
    bot_api.bots_update,
    bot_api.bots_delete,
    agent_api.agents_list,
    agent_api.agents_get,
    control_api.fs_list,
    control_api.fs_grant,
    control_api.fs_revoke,
    control_api.control_get,
    control_api.control_confirm,
    control_api.control_set,
    control_api.audit_list,
    agent_api.agents_switch_runtime,
    model_api.models_list,
    message_api.messages_send,
    message_api.messages_reroute,
    message_api.messages_list,
    message_api.turns_snapshot,
    message_api.turns_cancel,
    pending_api.pending_list,
    pending_api.pending_answer,
    mcp_api.mcp_list,
    skill_api.skills_list,
    memory_api.memories_list,
    memory_api.memories_update,
    memory_api.memories_delete,
    memory_api.memories_pin,
    evals_api.evals_runs,
    evals_api.evals_scores,
    fleet_api.fleet_overview,
    fleet_api.fleet_brief,
    routine_api.routines_list,
    routine_api.routines_create,
    routine_api.routines_update,
    routine_api.routines_pause,
    routine_api.routines_resume,
    routine_api.routines_cancel,
    routine_api.routines_test,
    routine_api.routines_runs,
    voice_api.voice_transcribe,
    voice_api.voice_speak,
    voice_api.voice_status,
    browser_api.browser_view_open,
    browser_api.browser_view_close,
    browser_api.browser_input,
    browser_api.browser_assist_done,
    screen_api.screen_sources,
    screen_api.screen_open,
    screen_api.screen_control,
    screen_api.screen_close,
    screen_api.screen_snapshot,
    screen_api.screen_input,
    screen_api.screen_stop_bot,
    share_api.shares_create,
    share_api.shares_list,
    share_api.shares_revoke,
    pairing_api.pairing_start,
    device_api.devices_list,
    device_api.devices_rename,
    device_api.devices_revoke,
    device_api.devices_self,
    push_api.push_register,
    device_grant_api.device_grants_list,
    device_grant_api.device_grants_grant,
    device_grant_api.device_grants_revoke,
    device_upload_api.device_upload,
)

_SHARE_HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}

CSP = (
    "default-src 'self'; connect-src 'self'; img-src 'self' data:; "
    "style-src 'self' 'unsafe-inline'; media-src 'self' blob:"
)
_FORBIDDEN_ORIGIN = "forbidden origin"
_FORBIDDEN_HOST = "forbidden host"
_LOGIN_LOOPBACK_ONLY = "login is loopback only"
_DEV_ORIGIN = "http://localhost:5173"
_DEV_HOST = "localhost:5173"

type _Asgi = Callable[[Scope, Receive, Send], Awaitable[None]]


@dataclass
class Runtime:
    """Bind address the guard and ``--open`` share with the server."""

    host: str
    port: int
    open_browser: bool = False


@dataclass
class AppState:
    settings: Settings
    runtime: Runtime
    token: str = ""
    hub: Hub | None = None
    outbox: Outbox | None = None
    oplog: OpLog | None = None


def check_credentials(presented: str, expected: str) -> bool:
    """Return whether ``presented`` is the current loopback token.

    The Origin/Host guard must not call this. A foreign request is refused
    before any credential lookup (D8).
    """
    if presented == "" or expected == "":
        return False
    left = presented.encode()
    right = expected.encode()
    if len(left) != len(right):
        return False
    return hmac.compare_digest(left, right)


def web_dist_path() -> Path:
    """SPA directory: ``SEVN_WEB_DIST`` or the packaged ``sevn/_web`` tree."""
    raw = os.environ.get("SEVN_WEB_DIST")
    if raw:
        return Path(raw)
    return Path(__file__).resolve().parent / "_web"


def create_app(settings: Settings) -> ASGIApp:
    """Build the FastAPI app. The lifespan opens the store and writes the token."""
    if not _REGISTERED:
        raise RuntimeError("system methods are not registered")
    state = AppState(
        settings=settings,
        runtime=Runtime(host=settings.http.host, port=settings.http.port),
    )
    app = FastAPI(lifespan=_lifespan)
    app.state.sevn = state
    app.add_middleware(OriginGuard, state=state)
    if settings.public_mode:
        app.add_middleware(PublicModeGuard)
    app.include_router(hooks_router(lambda: _require_hub(state)))

    @app.get("/health")
    async def health() -> dict[str, str]:
        hub = _require_hub(state)
        return {"status": "ok", "version": __version__, "host_id": hub.identity.host_id}

    @app.get("/auth/login")
    async def login(request: Request, token: str = "") -> Response:
        # Plan 0055 D4: only a loopback request may trade the token for a cookie. This runs
        # after the Host and Origin guard and before the token is looked at.
        if not _loopback_request(request.scope, request.headers, state.runtime.port):
            return PlainTextResponse(_LOGIN_LOOPBACK_ONLY, status_code=403)
        if not check_credentials(token, state.token):
            return PlainTextResponse("unauthorized", status_code=401)
        response = RedirectResponse(url="/", status_code=303)
        response.set_cookie(
            "sevn_session",
            token,
            path="/",
            httponly=True,
            samesite="strict",
        )
        return response

    @app.get("/oauth/mcp/callback")
    async def oauth_callback(request: Request) -> Response:
        if not _loopback_request(request.scope, request.headers, state.runtime.port):
            return PlainTextResponse("OAuth callback is loopback only", status_code=403)
        nonce = request.query_params.get("state", "")
        code = request.query_params.get("code", "")
        if not nonce or not code:
            return PlainTextResponse(
                "MCP sign-in was not completed", status_code=400, headers=_SHARE_HEADERS
            )
        try:
            await mcp_oauth.complete(nonce, code, loopback=True, device_id=None)
        except ProtocolError:
            return PlainTextResponse(
                "MCP sign-in was not completed", status_code=400, headers=_SHARE_HEADERS
            )
        return RedirectResponse("/", status_code=303, headers=_SHARE_HEADERS)

    @app.get("/share/{share_id}/{secret}/data")
    async def share_data(share_id: str, secret: str) -> Response:
        """A read-only snapshot for a share link. Any failure is the same 404."""
        try:
            snapshot = await shared_snapshot(share_id, secret)
        except DomainError:
            return JSONResponse({"error": "not found"}, status_code=404, headers=_SHARE_HEADERS)
        return JSONResponse(snapshot.model_dump(mode="json"), headers=_SHARE_HEADERS)

    @app.get("/apps/frame")
    async def app_frame() -> Response:
        return Response(APP_FRAME, media_type="text/html", headers=APP_HEADERS)

    @app.get("/apps/{attachment_id}")
    async def serve_app(attachment_id: str, request: Request) -> Response:
        # The transfer follows the loopback cookie policy before reading any stored HTML.
        cookie = request.cookies.get("sevn_session", "")
        if not _loopback_request(
            request.scope, request.headers, state.runtime.port
        ) or not check_credentials(cookie, state.token):
            return PlainTextResponse("unauthorized", status_code=401, headers=APP_HEADERS)
        attachment = await app_attachment(attachment_id)
        if attachment is None:
            return PlainTextResponse("not found", status_code=404, headers=APP_HEADERS)
        return Response(attachment.html, media_type="text/html", headers=APP_HEADERS)

    @app.websocket("/ws")
    async def ws(websocket: WebSocket) -> None:
        await _serve_socket(websocket, state)

    dist = web_dist_path()
    if dist.is_dir():
        app.mount(
            "/",
            _Spa(directory=str(dist), http=settings.http, edge_url=settings.edge.url),
            name="spa",
        )
    return app


async def _expire_loop() -> None:
    """Apply the idle and archive clocks while the host runs."""
    while True:
        try:
            await expire_agents()
        except Exception:  # noqa: BLE001 — one failed sweep must not stop the loop
            logger.exception("agent expiry failed")
        await asyncio.sleep(600)


@asynccontextmanager
async def _lifespan(app: ASGIApp) -> AsyncGenerator[None]:
    """Telemetry wraps the host: it starts before the store opens and flushes last (D2)."""
    state = _state(app)
    await asyncio.to_thread(_ensure_home, Paths.from_env().home)
    telemetry = await asyncio.to_thread(start_observability, state.settings)
    traced = app if telemetry.exporter != "none" and isinstance(app, FastAPI) else None
    if traced is not None:
        _instrument(traced)
    try:
        async with _host_lifespan(app):
            # Host gauges read the store, so they start once it is open (D9).
            sampler = (
                asyncio.create_task(host_metrics.run()) if telemetry.exporter != "none" else None
            )
            try:
                yield
            finally:
                if sampler is not None:
                    sampler.cancel()
                    with suppress(asyncio.CancelledError):
                        await sampler
    finally:
        if traced is not None:
            _uninstrument(traced)
        await asyncio.to_thread(telemetry.shutdown)


def start_observability(settings: Settings) -> ObservabilityHandle:
    """Never raises: tracing must not fail startup. Off reads no host identity."""
    try:
        if choose_exporter(settings) == "none":
            return ObservabilityHandle("none")
        identity = _identity(settings)
    except Exception as exc:  # noqa: BLE001 — tracing must not fail startup
        logger.warning(
            "observability is off: secret backend unavailable ({kind})", kind=type(exc).__name__
        )
        return ObservabilityHandle("none")
    return setup(settings, identity)


def _identity(settings: Settings) -> HostIdentity:
    return load_or_create(open_backend(settings, Paths.from_env()))


def _instrument(app: FastAPI) -> None:
    try:
        instrument_fastapi(app)
    except Exception as exc:  # noqa: BLE001 — tracing must not fail startup
        logger.warning("observability: HTTP spans are off ({kind})", kind=type(exc).__name__)


def _uninstrument(app: FastAPI) -> None:
    try:
        uninstrument_fastapi(app)
    except Exception as exc:  # noqa: BLE001 — tracing must not fail shutdown
        logger.warning("observability: HTTP span removal failed ({kind})", kind=type(exc).__name__)


@asynccontextmanager
async def _host_lifespan(app: ASGIApp) -> AsyncGenerator[None]:
    state = _state(app)
    paths = Paths.from_env()
    await asyncio.to_thread(_ensure_home, paths.home)
    url = f"sqlite+aiosqlite:///{paths.db}"
    await upgrade(url)
    outbox = Outbox(url)
    oplog = OpLog(url)
    state.outbox = outbox
    state.oplog = oplog
    await _retain(outbox, oplog)
    await _prune_evals()
    browser: asyncio.Task[None] | None = None
    control_server: _ControlServer | None = None
    expiry: asyncio.Task[None] | None = None
    routines: asyncio.Task[None] | None = None
    upload_cleanup: asyncio.Task[None] | None = None
    worker: Worker | None = None
    link_supervisor: LinkSupervisor | None = None
    resumes: list[asyncio.Task[None]] = []
    retention = asyncio.create_task(_retain_loop(outbox, oplog))
    try:
        state.hub = Hub(outbox, oplog)
        await close_orphaned_sessions(state.hub)
        await recover_interrupted(state.hub)
        recovered = await recover()
        worker = bind(state.hub)
        await recover_peer_replies()
        expiry = asyncio.create_task(_expire_loop())
        routines = asyncio.create_task(Scheduler(state.hub).run())
        upload_cleanup = asyncio.create_task(files_api.upload_cleanup_loop())
        for item in recovered.resume:
            logger.info("resuming answered turn {turn_id}", turn_id=item.turn_id)
            resumes.append(
                asyncio.create_task(worker.resume(item.agent_id, item.turn_id, item.decisions))
            )
        for agent_id in recovered.kick:
            worker.kick(agent_id)
        state.token = await asyncio.to_thread(_write_token, paths.run / "token")
        await asyncio.to_thread(
            _write_bind,
            paths.run / "bind",
            state.runtime.host,
            state.runtime.port,
        )
        register("loopback/token", state.token)
        link_supervisor = LinkSupervisor(paths=paths, hub=state.hub, settings=state.settings)
        try:
            await link_supervisor.start()
        except (OSError, LinkError) as exc:
            logger.warning("link supervisor unavailable: {}", exc)
        else:
            link_transport.set_active(link_supervisor)
        control_server = await _ControlServer.start(app, paths)
        if state.runtime.open_browser:
            browser = asyncio.create_task(_open_browser(state))
        yield
    finally:
        if link_transport.active() is link_supervisor:
            link_transport.set_active(None)
        if link_supervisor is not None:
            with suppress(Exception):
                await link_supervisor.stop()
        await mcp_oauth.shutdown()
        set_fanout_clock(None)
        if control_server is not None:
            await control_server.stop()
        retention.cancel()
        with suppress(asyncio.CancelledError):
            await retention
        for task in resumes:
            if not task.done():
                task.cancel()
        for task in resumes:
            with suppress(asyncio.CancelledError, Exception):
                await task
        if browser is not None:
            browser.cancel()
            with suppress(asyncio.CancelledError):
                await browser
        if expiry is not None:
            expiry.cancel()
            with suppress(asyncio.CancelledError):
                await expiry
        if routines is not None:
            routines.cancel()
            with suppress(asyncio.CancelledError):
                await routines
        if upload_cleanup is not None:
            upload_cleanup.cancel()
            with suppress(asyncio.CancelledError):
                await upload_cleanup
        if worker is not None:
            await worker.aclose()
        await online_evals.drain_for(_ONLINE_EVALS_DRAIN_S)
        # Bots' Chrome processes and the computer-use driver never outlive the host.
        await close_browsers()
        await close_computer()
        await outbox.aclose()
        await oplog.aclose()


class OriginGuard:
    """Refuse foreign Origin or Host on ``/ws`` and ``/auth/*`` before auth (D8)."""

    def __init__(self, app: _Asgi, state: AppState) -> None:
        self._app = app
        self._state = state

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in {"http", "websocket"}:
            await self._app(scope, receive, send)
            return
        path = scope.get("path")
        if not isinstance(path, str) or not _guarded(path):
            await self._app(scope, receive, send)
            return
        message = refusal(
            Headers(scope=scope),
            self._state.runtime.port,
            server=scope.get("server"),
            http=self._state.settings.http,
            control=from_control_socket(scope),
        )
        if message is None:
            await self._app(scope, receive, send)
            return
        if scope["type"] == "websocket":
            await _reject_websocket(send, message)
            return
        response = PlainTextResponse(message, status_code=403)
        await response(scope, receive, send)


class PublicModeGuard:
    """D9 (plan 0080): on fly.io/public hosts only ``/health`` and ``/hooks/*`` exist.

    Every other HTTP path is 404 at the app (no SPA, no ``/ws``); a websocket upgrade
    is refused. Fail-closed: no origin/auth path is reachable through a public proxy.
    """

    def __init__(self, app: _Asgi) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in {"http", "websocket"}:
            await self._app(scope, receive, send)
            return
        path = scope.get("path")
        if isinstance(path, str) and (
            path == "/health" or path == "/hooks" or path.startswith("/hooks/")
        ):
            await self._app(scope, receive, send)
            return
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008, "reason": "not_found"})
            return
        response = JSONResponse({"error": "not_found"}, status_code=404)
        await response(scope, receive, send)


class _Spa(StaticFiles):
    def __init__(self, directory: str, http: HttpSettings, edge_url: str | None = None) -> None:
        super().__init__(directory=directory, html=True)
        self._http = http
        self._edge_url = edge_url

    async def get_response(self, path: str, scope: Scope) -> Response:
        try:
            response = await super().get_response(path, scope)
        except HTTPException as exc:
            # A missing file raises. It is not a response whose status is 404.
            if exc.status_code != 404 or not _client_route(path):
                raise
            response = await super().get_response("index.html", scope)
        if response.status_code == 404 and _client_route(path):
            response = await super().get_response("index.html", scope)
        response.headers["Content-Security-Policy"] = content_security_policy(
            self._http, self._edge_url
        )
        # A share link carries its secret in the path; keep it out of Referer.
        response.headers["Referrer-Policy"] = "no-referrer"
        return response


def _client_route(path: str) -> bool:
    """App paths such as ``bots/<id>`` fall back to the SPA. Asset files do not."""
    name = path.rsplit("/", 1)[-1]
    return "." not in name


def refusal(
    headers: Headers,
    port: int,
    *,
    server: object = None,
    http: HttpSettings | None = None,
    control: bool = False,
) -> str | None:
    """Return a 403 body, or ``None`` when the request may proceed.

    Host is checked first, then Origin (same-origin, or an exact ``http.allowed_origins``
    entry). This function does not read tokens or cookies. A request on the unix control
    socket skips the Host check: no browser can dial it, so there is no rebinding to stop.
    """
    settings = http if http is not None else HttpSettings()
    names = _allowed_hosts(port, settings)
    host = headers.get("host")
    presented = host.strip().lower() if host is not None else ""
    if not control and presented not in names and not _testclient_socket(presented, server):
        return _FORBIDDEN_HOST
    origin = headers.get("origin")
    if origin is None or origin.strip() == "":
        return None
    origin = origin.strip()
    allowed = {f"http://{item}" for item in names} | {f"https://{item}" for item in names}
    allowed.update(entry.strip() for entry in settings.allowed_origins if entry.strip())
    if os.environ.get("SEVN_DEV") == "1":
        allowed.add(_DEV_ORIGIN)
    if origin not in allowed:
        return _FORBIDDEN_ORIGIN
    return None


def _allowed_hosts(port: int, http: HttpSettings) -> set[str]:
    """Host values the guard accepts: loopback with the bound port, plus the merged list."""
    hosts = {f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"}
    # Vite forwards the browser Host. D8 already allows this origin when SEVN_DEV=1.
    if os.environ.get("SEVN_DEV") == "1":
        hosts.add(_DEV_HOST)
    hosts.update(http.merged_allowed_hosts())
    return hosts


# Characters that would end a CSP source or directive. An entry holding one is dropped.
_CSP_UNSAFE = frozenset(" \t\r\n;,'\"")


def _edge_csp_sources(edge_url: str | None) -> list[str]:
    if not edge_url:
        return []
    parsed = urlsplit(edge_url.strip())
    host = parsed.netloc
    if not host:
        return []
    scheme = parsed.scheme.lower()
    if scheme in {"https", "wss"}:
        return [f"https://{host}", f"wss://{host}"]
    if scheme in {"http", "ws"}:
        return [f"http://{host}", f"ws://{host}"]
    return []


def content_security_policy(http: HttpSettings, edge_url: str | None = None) -> str:
    """The SPA's CSP (plan 0055 D8).

    ``connect-src`` is ``'self'``, then ``wss://`` for every allowed host, the configured
    edge URL (both fetch and WebSocket schemes), then ``http.connect_src``. With none set
    it is exactly ``CSP``.
    """
    sources = ["'self'"]
    candidates = [f"wss://{name}" for name in http.merged_allowed_hosts()]
    candidates.extend(_edge_csp_sources(edge_url))
    candidates.extend(entry.strip() for entry in http.connect_src)
    for source in candidates:
        if source and source not in sources and not _CSP_UNSAFE.intersection(source):
            sources.append(source)
    if len(sources) == 1:
        return CSP
    return CSP.replace("connect-src 'self'", "connect-src " + " ".join(sources), 1)


def _testclient_socket(host: str, server: object) -> bool:
    """Starlette's TestClient opens WebSockets at ``ws://testserver`` (port 80).

    ``scope["server"]`` is set by the ASGI server, not the client. Uvicorn reports
    the real bind address, so a browser cannot claim this socket.
    """
    if host != "testserver":
        return False
    if isinstance(server, list):
        items = cast("list[object]", server)
    elif isinstance(server, tuple):
        items = list(cast("tuple[object, ...]", server))
    else:
        return False
    if len(items) != 2:
        return False
    name, bound = items
    return name == "testserver" and bound == 80


def _guarded(path: str) -> bool:
    return path in {"/ws", "/auth", "/hooks", "/oauth/mcp/callback"} or path.startswith(
        ("/auth/", "/hooks/")
    )


_OUTBOX_AGE = timedelta(days=7)
_OUTBOX_ROWS = 100_000
_RETAIN_EVERY_S = 3600


def _ensure_home(home: Path) -> None:
    home.mkdir(parents=True, exist_ok=True, mode=0o700)


async def _retain(outbox: Outbox, oplog: OpLog) -> None:
    await outbox.prune(_OUTBOX_AGE, _OUTBOX_ROWS)
    await oplog.prune()


async def _prune_evals() -> None:
    """Drop eval runs past their 90-day retention (plan 0095 D5), at startup and hourly.

    Never fails startup or the retention loop.
    """
    try:
        removed = await prune_eval_runs()
    except Exception:  # noqa: BLE001 — retention must not stop the host
        logger.exception("eval retention failed")
        return
    if removed:
        logger.info("pruned {count} old eval runs", count=removed)


async def _retain_loop(outbox: Outbox, oplog: OpLog) -> None:
    while True:
        await asyncio.sleep(_RETAIN_EVERY_S)
        try:
            await _retain(outbox, oplog)
        except Exception:  # noqa: BLE001 — retention must not kill the host
            logger.exception("retention failed")
        await _prune_evals()


def _require_hub(state: AppState) -> Hub:
    if state.hub is None:
        raise RuntimeError("hub is not started")
    return state.hub


def _state(app: ASGIApp) -> AppState:
    sevn_state = getattr(app, "state", None)
    found = getattr(sevn_state, "sevn", None)
    if not isinstance(found, AppState):
        raise RuntimeError("sevn app state is missing")
    return found


async def _serve_socket(websocket: WebSocket, state: AppState) -> None:
    hub = _require_hub(state)
    await websocket.accept()
    raw_cookie = websocket.cookies.get("sevn_session")
    cookie = raw_cookie if raw_cookie else None
    session = Session(
        WsConnection(websocket),
        hub,
        token=state.token,
        queue_limit=state.settings.protocol.session_queue_limit,
        cookie=cookie,
        loopback=_loopback_request(websocket.scope, websocket.headers, state.runtime.port),
        allowed_hosts=sorted(_allowed_hosts(state.runtime.port, state.settings.http)),
        allowed_origins=sorted(state.settings.http.allowed_origins),
        mcp_callback_url=f"http://127.0.0.1:{state.runtime.port}/oauth/mcp/callback",
    )
    await session.run()


# Headers a reverse proxy (``tailscale serve`` among them) adds. Any one of them makes
# the request non-loopback, even with an empty value. Only their presence is checked;
# none of them is ever read, and never as identity (plan 0055 D4, W0.3).
_PROXY_HEADERS = (
    "forwarded",
    "x-forwarded-for",
    "x-forwarded-host",
    "x-forwarded-proto",
    "x-real-ip",
    "tailscale-user-login",
    "tailscale-user-name",
    "tailscale-user-profile-pic",
    "tailscale-headers-info",
)


def _proxied(headers: Headers) -> bool:
    return any(name in headers for name in _PROXY_HEADERS)


def _loopback_request(scope: Mapping[str, object], headers: Headers, port: int) -> bool:
    """D4 for either listener: the control socket, or the TCP rule in ``is_loopback``."""
    if from_control_socket(scope):
        return not _proxied(headers)
    client = scope.get("client")
    peer: str | None = None
    if isinstance(client, tuple | list):
        items = cast("tuple[object, ...] | list[object]", client)
        if items and isinstance(items[0], str):
            peer = items[0]
    return is_loopback(headers, peer, port)


def is_loopback(headers: Headers, peer: str | None, port: int) -> bool:
    """Whether a request is a loopback owner request (plan 0055 D4).

    True only when the peer address is loopback, ``Host`` names ``127.0.0.1``,
    ``localhost`` or ``[::1]`` with the bound ``port``, and no proxy header is present.
    ``tailscale serve`` connects from 127.0.0.1, so the proxy headers decide that case.
    """
    if peer is None:
        return False
    try:
        address = ipaddress.ip_address(peer)
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    if not address.is_loopback:
        return False
    host = headers.get("host")
    if host is None:
        return False
    local = {f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"}
    if host.strip().lower() not in local:
        return False
    return not _proxied(headers)


# Set on the ASGI scope by ``_ControlListener`` only. Uvicorn builds every TCP scope itself,
# so a client cannot add this key; nothing else in the host sets it.
_CONTROL_SCOPE_KEY = "sevn.control"


def from_control_socket(scope: Mapping[str, object]) -> bool:
    """Whether the request arrived on the host's unix control socket."""
    return scope.get(_CONTROL_SCOPE_KEY) is True


class _ControlListener:
    """The app as served on the control socket: it marks each request as such."""

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] in {"http", "websocket"}:
            scope = {**scope, _CONTROL_SCOPE_KEY: True}
        await self._app(scope, receive, send)


class _QuietServer(uvicorn.Server):
    """The main server owns the process signals; this one never touches them."""

    @contextlib.contextmanager
    def capture_signals(self) -> Generator[None]:
        yield


class _ControlServer:
    """The app on ``<home>/run/control.sock`` (0600), next to the TCP listener (WV F1-F2).

    It shares the app (state, hub) and runs no lifespan of its own. Only connections
    on it can be loopback without the TCP rule's peer and Host checks.
    """

    def __init__(
        self, server: uvicorn.Server, task: asyncio.Task[None], path: Path, run: Path
    ) -> None:
        self._server = server
        self._task = task
        self._path = path
        self._run = run

    @classmethod
    async def start(cls, app: ASGIApp, paths: Paths) -> _ControlServer | None:
        try:
            path = await asyncio.to_thread(control.server_path, paths.home, paths.run)
            sock = await asyncio.to_thread(_bind_control, path, paths.run)
        except (OSError, control.ControlPathError) as exc:
            logger.error("control socket unavailable: {}", exc)
            return None
        config = uvicorn.Config(
            _ControlListener(app),
            lifespan="off",
            log_config=None,
            access_log=False,
            proxy_headers=False,
            timeout_graceful_shutdown=2,
        )
        server = _QuietServer(config)
        task = asyncio.create_task(server.serve(sockets=[sock]))
        return cls(server, task, path, paths.run)

    async def stop(self) -> None:
        self._server.should_exit = True
        try:
            await asyncio.wait_for(asyncio.shield(self._task), 5)
        except TimeoutError:
            self._task.cancel()
        except Exception:  # noqa: BLE001 — shutdown must still remove the socket
            logger.exception("control socket server failed")
        with suppress(asyncio.CancelledError, Exception):
            await self._task
        await asyncio.to_thread(_remove_control, self._path, self._run)


def _bind_control(path: Path, run: Path) -> socket.socket:
    """Bind the unix socket 0600; replace only a stale socket, never another file.

    ``run`` holds the token and the pointer and is made 0700 here too, so the socket is
    never bound before its directory is private (clients refuse it otherwise, WV F4).
    """
    run.mkdir(mode=0o700, parents=True, exist_ok=True)
    run.chmod(0o700)
    if not control.trusted_dir(path.parent):
        raise control.ControlPathError(f"{path.parent} is not private to this user")
    with suppress(FileNotFoundError):
        if not stat.S_ISSOCK(path.lstat().st_mode):
            raise control.ControlPathError(f"{path} exists and is not a socket")
        path.unlink()
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.bind(str(path))
        os.chmod(path, 0o600)
    except OSError:
        sock.close()
        raise
    pointer = run / control.POINTER_NAME
    if path == run / control.SOCKET_NAME:
        pointer.unlink(missing_ok=True)
    else:
        descriptor = os.open(pointer, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(descriptor, (str(path) + "\n").encode("utf-8"))
        finally:
            os.close(descriptor)
    return sock


def _remove_control(path: Path, run: Path) -> None:
    with suppress(OSError):
        if stat.S_ISSOCK(path.lstat().st_mode):
            path.unlink()
    if path != run / control.SOCKET_NAME:
        (run / control.POINTER_NAME).unlink(missing_ok=True)
        with suppress(OSError):
            path.parent.rmdir()


async def _reject_websocket(send: Send, message: str) -> None:
    body = message.encode("utf-8")
    await send(
        {
            "type": "websocket.http.response.start",
            "status": 403,
            "headers": [(b"content-type", b"text/plain; charset=utf-8")],
        }
    )
    await send({"type": "websocket.http.response.body", "body": body})


def _write_bind(path: Path, host: str, port: int) -> None:
    """Publish the address this process bound so the probe does not dial config."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"{host}\n{port}\n", encoding="ascii")


def _write_token(path: Path) -> str:
    token = secrets.token_urlsafe(32)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.parent.chmod(0o700)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(descriptor, (token + "\n").encode("ascii"))
    finally:
        os.close(descriptor)
    os.chmod(path, 0o600)
    return token


async def _open_browser(state: AppState) -> None:
    """Open the login URL once the port accepts connections. The URL is not logged."""
    host = state.runtime.host
    if host in {"0.0.0.0", "::"}:  # noqa: S104
        host = "127.0.0.1"
    url = f"http://{host}:{state.runtime.port}/auth/login?token={state.token}"
    try:
        deadline = asyncio.get_running_loop().time() + 10
        while asyncio.get_running_loop().time() < deadline:
            if await asyncio.to_thread(_port_open, host, state.runtime.port):
                await asyncio.to_thread(webbrowser.open, url)
                return
            await asyncio.sleep(0.05)
    except OSError:
        logger.error("could not open the browser")
        return
    logger.error("could not open the browser")


def _port_open(host: str, port: int) -> bool:
    import socket

    try:
        with socket.create_connection((host, port), timeout=0.2):
            return True
    except OSError:
        return False
