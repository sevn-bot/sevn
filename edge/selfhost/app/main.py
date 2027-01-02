"""Self-hosted edge (plan 0080 D5): the same routes and frames as the Cloudflare Worker.

FastAPI + per-host WebSocket routing, SQLite ``host_id -> pubkey``, TURN REST HMAC-SHA1
credentials, raw webhook forwarding, push envelope validation and presence. Bodies, tokens,
credentials and envelope ciphertext never appear in logs or storage.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import ipaddress
import json
import logging
import logging.config
import os
import re
import socket
import time
import uuid
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, Response
from store import HostStore

logger = logging.getLogger("sevn_edge")


class BodyTooLarge(Exception):
    """A public request body exceeded its endpoint cap."""


MAX_SKEW_S = 60
MAX_HOOK_BODY = 1024 * 1024
MAX_TURN_BODY = 64 * 1024
MAX_PUSH_BODY = 256 * 1024
HOOK_TIMEOUT_S = 10.0
PRESENCE_TIMEOUT_S = 3.0
HOST_AUTH_TIMEOUT_S = 5.0
PEER_ACCEPT_TIMEOUT_S = 10.0
MAX_PENDING_PEER_FRAMES = 16
MAX_PENDING_PEER_BYTES = 64 * 1024
MAX_WS_MESSAGE_BYTES = 64 * 1024
MAX_PENDING_PEERS_PER_CLIENT = 8
MAX_PENDING_PEERS_PER_HOST = 64
MAX_PENDING_REQUESTS_PER_HOST = 32
MAX_PEER_HELLOS_PER_CLIENT_WINDOW = 16
MAX_PEER_HELLOS_PER_HOST_WINDOW = 256
PEER_HELLO_WINDOW_S = 10.0
TURN_TTL_S = 3600
DEFAULT_TURN_URLS = (
    "turn:turn.example:3478?transport=udp",
    "turn:turn.example:3478?transport=tcp",
)
_HEX = re.compile(r"^[0-9a-f]{64}$")
APNS_JWT_REFRESH_S = 40 * 60
_APNS_JWT_CACHE: dict[str, tuple[int, str]] = {}
MAX_APNS_ERROR_BODY = 8 * 1024
APNS_KNOWN_REASONS = frozenset(
    {
        "BadCollapseId",
        "BadDeviceToken",
        "BadExpirationDate",
        "BadMessageId",
        "BadPriority",
        "BadTopic",
        "DeviceTokenNotForTopic",
        "DuplicateHeaders",
        "IdleTimeout",
        "MissingDeviceToken",
        "MissingTopic",
        "PayloadEmpty",
        "TopicDisallowed",
        "BadCertificate",
        "BadCertificateEnvironment",
        "ExpiredProviderToken",
        "Forbidden",
        "InvalidProviderToken",
        "MissingProviderToken",
        "BadPath",
        "MethodNotAllowed",
        "PayloadTooLarge",
        "TooManyProviderTokenUpdates",
        "TooManyRequests",
        "InternalServerError",
        "ServiceUnavailable",
        "Shutdown",
        "Unregistered",
    }
)
_ALLOWED_LOG_FIELDS = frozenset({"host_id", "route_id", "peer", "status", "code", "reason"})


def _ws_frame_too_large(raw: str) -> bool:
    return len(raw.encode("utf-8")) > MAX_WS_MESSAGE_BYTES


def log_event(event: str, **fields: object) -> None:
    """Structured log line: only allowlisted routing fields are ever emitted."""
    payload: dict[str, object] = {"log": event}
    for key, value in fields.items():
        if key in _ALLOWED_LOG_FIELDS and isinstance(value, (str, int, bool)):
            payload[key] = value
    logger.info(json.dumps(payload, sort_keys=True))


def b64u(bytes_value: bytes) -> str:
    return base64.urlsafe_b64encode(bytes_value).decode("ascii").rstrip("=")


def unb64u(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def to_std_base64(bytes_value: bytes) -> str:
    return base64.b64encode(bytes_value).decode("ascii")


def unix_now() -> int:
    return int(time.time())


def skew_ok(ts: int, now: int | None = None) -> bool:
    current = unix_now() if now is None else now
    return abs(current - ts) <= MAX_SKEW_S


def verify_ed25519(pubkey_b64: str, message: bytes, sig_b64: str) -> bool:
    try:
        raw_pub = unb64u(pubkey_b64)
        raw_sig = unb64u(sig_b64)
        if len(raw_pub) != 32 or len(raw_sig) != 64:
            return False
        Ed25519PublicKey.from_public_bytes(raw_pub).verify(raw_sig, message)
        return True
    except (ValueError, InvalidSignature):
        return False


def verify_host_http(store: HostStore, headers: Any, raw_body: bytes) -> str | None:
    host_id = str(headers.get("x-sevn-host") or "")
    ts_text = str(headers.get("x-sevn-ts") or "")
    sig = str(headers.get("x-sevn-sig") or "")
    if host_id == "" or sig == "" or re.fullmatch(r"[0-9]{1,12}", ts_text) is None:
        return None
    ts = int(ts_text)
    if not skew_ok(ts):
        return None
    pubkey = store.get(host_id)
    if pubkey is None:
        return None
    digest = hashlib.sha256(raw_body).hexdigest()
    message = f"sevn-v1|push|{host_id}{ts}{digest}".encode()
    return host_id if verify_ed25519(pubkey, message, sig) else None


def mint_turn(
    turn_secret: str, turn_urls: tuple[str, ...], host_id: str, who: str
) -> dict[str, object]:
    exp = unix_now() + TURN_TTL_S
    username = f"{exp}:{host_id}:{who}"
    digest = hmac.new(turn_secret.encode(), username.encode(), hashlib.sha1).digest()
    return {
        "urls": list(turn_urls),
        "username": username,
        "credential": base64.b64encode(digest).decode("ascii"),
        "ttl": TURN_TTL_S,
    }


def validate_push(payload: object) -> bool:
    if not isinstance(payload, dict):
        return False
    device_id = payload.get("device_id")
    if not isinstance(device_id, str) or device_id == "":
        return False
    envelope = payload.get("envelope")
    if not isinstance(envelope, dict):
        return False
    if (
        envelope.get("v") != 1
        or envelope.get("kid") != device_id
        or not isinstance(envelope.get("kid"), str)
        or not isinstance(envelope.get("ts"), int)
        or isinstance(envelope.get("ts"), bool)
        or not isinstance(envelope.get("exp"), int)
        or isinstance(envelope.get("exp"), bool)
        or not isinstance(envelope.get("n"), str)
        or not isinstance(envelope.get("ct"), str)
    ):
        return False
    ts = int(envelope["ts"])
    exp = int(envelope["exp"])
    if exp <= ts or exp > ts + 3600:
        return False
    try:
        if len(unb64u(str(envelope["n"]))) != 24:
            return False
        if len(unb64u(str(envelope["ct"]))) == 0:
            return False
    except ValueError:
        return False
    token = payload.get("token")
    return token is None or isinstance(token, str)


def parse_activity_push(payload: object) -> dict[str, object] | None:
    """Validate one D5 Live Activity update request from the host (plan 0090)."""
    if not isinstance(payload, dict):
        return None
    device_id = payload.get("device_id")
    if payload.get("kind") != "activity" or not isinstance(device_id, str) or device_id == "":
        return None
    envelope = payload.get("envelope")
    if not isinstance(envelope, dict):
        return None
    if (
        envelope.get("v") != 1
        or envelope.get("kid") != device_id
        or not isinstance(envelope.get("kid"), str)
        or not isinstance(envelope.get("ts"), int)
        or isinstance(envelope.get("ts"), bool)
        or not isinstance(envelope.get("exp"), int)
        or isinstance(envelope.get("exp"), bool)
        or not isinstance(envelope.get("n"), str)
        or not isinstance(envelope.get("ct"), str)
    ):
        return None
    ts = int(envelope["ts"])
    exp = int(envelope["exp"])
    if exp <= ts or exp > ts + 3600:
        return None
    try:
        if len(unb64u(str(envelope["n"]))) != 24 or len(unb64u(str(envelope["ct"]))) == 0:
            return None
    except ValueError:
        return None
    token = payload.get("token")
    if token is not None and not isinstance(token, str):
        return None
    activity = payload.get("activity")
    if not isinstance(activity, dict):
        return None
    event = activity.get("event")
    if event not in {"update", "end"}:
        return None
    timestamp = activity.get("timestamp")
    stale_date = activity.get("stale_date")
    if (
        not isinstance(timestamp, int)
        or isinstance(timestamp, bool)
        or not isinstance(stale_date, int)
        or isinstance(stale_date, bool)
        or stale_date <= timestamp
        or stale_date > timestamp + 86_400
    ):
        return None
    priority = activity.get("priority")
    if priority not in {5, 10} or isinstance(priority, bool):
        return None
    state = activity.get("content_state")
    if not isinstance(state, dict) or not state:
        return None
    if not set(state).issubset({"running_count", "bot_name", "status"}):
        return None
    cleaned: dict[str, object] = {}
    if "running_count" in state:
        count = state["running_count"]
        if not isinstance(count, int) or isinstance(count, bool) or count < 0:
            return None
        cleaned["running_count"] = count
    if "bot_name" in state:
        name = state["bot_name"]
        if not isinstance(name, str) or not name.strip() or len(name) > 80:
            return None
        cleaned["bot_name"] = name
    if "status" in state:
        status = state["status"]
        if not isinstance(status, str) or not status.strip() or len(status) > 32:
            return None
        cleaned["status"] = status
    return {
        "device_id": device_id,
        "token": token,
        "event": event,
        "content_state": cleaned,
        "timestamp": timestamp,
        "stale_date": stale_date,
        "priority": priority,
        "envelope": envelope,
    }


def validate_presence(params: Any) -> tuple[str, int, str, str] | None:
    device = str(params.get("device") or "")
    ts_text = str(params.get("ts") or "")
    nonce = str(params.get("nonce") or "")
    sig = str(params.get("sig") or "")
    if (
        device == ""
        or sig == ""
        or re.fullmatch(r"[A-Za-z0-9_-]{22}", nonce) is None
        or re.fullmatch(r"[0-9]{1,12}", ts_text) is None
    ):
        return None
    ts = int(ts_text)
    if not skew_ok(ts):
        return None
    return device, ts, nonce, sig


async def _read_limited_body(request: Request, limit: int) -> bytes:
    """Read a request body with a hard byte cap, rejecting oversized Content-Length first."""
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            size = int(declared)
        except ValueError as exc:
            raise BodyTooLarge from exc
        if size < 0 or size > limit:
            raise BodyTooLarge
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > limit:
            raise BodyTooLarge
        body.extend(chunk)
    return bytes(body)


def _trusted_proxy_addresses() -> set[str]:
    raw = os.environ.get("SEVN_EDGE_TRUSTED_PROXY_IPS", "").strip()
    if raw:
        return {item.strip() for item in raw.split(",") if item.strip()}
    try:
        infos = socket.getaddrinfo("caddy", None, type=socket.SOCK_STREAM)
    except OSError:
        return set()
    return {str(info[4][0]) for info in infos}


def _client_address(websocket: WebSocket) -> str:
    peer = websocket.client.host if websocket.client is not None else ""
    if peer in _trusted_proxy_addresses():
        forwarded = websocket.headers.get("x-forwarded-for", "")
        candidate = forwarded.split(",")[-1].strip()
        if candidate:
            try:
                return str(ipaddress.ip_address(candidate))
            except ValueError:
                pass
    return peer


def _client_key(address: str) -> str:
    # In-memory rate-limit key only; raw client addresses are never stored or logged.
    return hashlib.sha256(address.encode("utf-8")).hexdigest()


@dataclass
class Peer:
    id: str
    client_key: str
    device_id: str
    ws: WebSocket
    accepted: bool = False
    pending: list[dict[str, object]] = field(default_factory=list)
    pending_bytes: int = 0
    accept_task: asyncio.Task[None] | None = None


@dataclass
class PairRequest:
    id: str
    client_key: str
    ws: WebSocket
    task: asyncio.Task[None] | None = None


@dataclass
class Host:
    host_id: str
    ws: WebSocket
    send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    peers: dict[str, Peer] = field(default_factory=dict)
    pairs: dict[str, PairRequest] = field(default_factory=dict)
    pending: dict[str, asyncio.Future[dict[str, object]]] = field(default_factory=dict)
    host_hello_window_start: float = 0.0
    host_hello_count: int = 0
    peer_hello_windows: dict[str, tuple[float, int]] = field(default_factory=dict)

    async def send(self, frame: dict[str, object]) -> None:
        async with self.send_lock:
            await self.ws.send_text(json.dumps(frame))

    def allow_peer_hello(self, client_key: str) -> bool:
        now = time.monotonic()
        if now - self.host_hello_window_start >= PEER_HELLO_WINDOW_S:
            self.host_hello_window_start = now
            self.host_hello_count = 0
        if self.host_hello_count >= MAX_PEER_HELLOS_PER_HOST_WINDOW:
            return False
        window = self.peer_hello_windows.get(client_key)
        if window is None or now - window[0] >= PEER_HELLO_WINDOW_S:
            if len(self.peer_hello_windows) > 1024:
                self.peer_hello_windows = {
                    key: value
                    for key, value in self.peer_hello_windows.items()
                    if now - value[0] < PEER_HELLO_WINDOW_S
                }
            self.peer_hello_windows[client_key] = (now, 1)
        else:
            if window[1] >= MAX_PEER_HELLOS_PER_CLIENT_WINDOW:
                return False
            self.peer_hello_windows[client_key] = (window[0], window[1] + 1)
        self.host_hello_count += 1
        return True


class Hub:
    def __init__(self) -> None:
        self.hosts: dict[str, Host] = {}
        self.lock = asyncio.Lock()

    async def register(self, host: Host) -> None:
        async with self.lock:
            old = self.hosts.get(host.host_id)
            self.hosts[host.host_id] = host
        if old is not None:
            await _safe_close(old.ws, 1000, "replaced")
            for peer in list(old.peers.values()):
                await _safe_close(peer.ws, 1011, "host_replaced")
            for pair in list(old.pairs.values()):
                if pair.task is not None:
                    pair.task.cancel()
                await _safe_close(pair.ws, 1011, "host_replaced")
            old.pairs.clear()
            for future in list(old.pending.values()):
                if not future.done():
                    future.set_result({"t": "error"})

    async def remove(self, host: Host) -> None:
        async with self.lock:
            if self.hosts.get(host.host_id) is host:
                self.hosts.pop(host.host_id, None)
        for peer in list(host.peers.values()):
            await _safe_close(peer.ws, 1011, "host_closed")
        for pair in list(host.pairs.values()):
            if pair.task is not None:
                pair.task.cancel()
            await _safe_close(pair.ws, 1011, "host_closed")
        host.pairs.clear()
        for future in list(host.pending.values()):
            if not future.done():
                future.set_result({"t": "error"})

    def host(self, host_id: str) -> Host | None:
        return self.hosts.get(host_id)

    def register_wait(self, host: Host, request_id: str) -> asyncio.Future[dict[str, object]]:
        loop = asyncio.get_running_loop()
        future: asyncio.Future[dict[str, object]] = loop.create_future()
        host.pending[request_id] = future
        return future

    async def wait_for_future(
        self,
        host: Host,
        request_id: str,
        future: asyncio.Future[dict[str, object]],
        limit: float,
    ) -> dict[str, object]:
        try:
            return await asyncio.wait_for(future, timeout=limit)
        except TimeoutError:
            return {"t": "timeout"}
        finally:
            host.pending.pop(request_id, None)

    async def wait_for(self, host: Host, request_id: str, limit: float) -> dict[str, object]:
        future = self.register_wait(host, request_id)
        return await self.wait_for_future(host, request_id, future, limit)

    def known_peer(self, host_id: str, device_id: str) -> bool:
        host = self.hosts.get(host_id)
        if host is None:
            return False
        return any(peer.accepted and peer.device_id == device_id for peer in host.peers.values())


async def _safe_close(ws: WebSocket, code: int, reason: str) -> None:
    with suppress(Exception):
        await ws.close(code=code, reason=reason)


def _apns_jwt(config: dict[str, str], now: int | None = None) -> str:
    issue = unix_now() if now is None else now
    cache_key = (
        f"{config['team_id']}:{config['key_id']}:"
        f"{hashlib.sha256(config['key_p8'].encode()).hexdigest()}"
    )
    cached = _APNS_JWT_CACHE.get(cache_key)
    if cached is not None and issue >= cached[0] and issue - cached[0] < APNS_JWT_REFRESH_S:
        return cached[1]
    key = serialization.load_pem_private_key(config["key_p8"].encode(), password=None)
    if not isinstance(key, ec.EllipticCurvePrivateKey):
        raise ValueError("APNS_KEY_P8 is not an EC private key")
    header = _b64u_json({"alg": "ES256", "kid": config["key_id"]})
    claims = _b64u_json({"iss": config["team_id"], "iat": issue})
    signing_input = f"{header}.{claims}"
    der = key.sign(signing_input.encode(), ec.ECDSA(hashes.SHA256()))
    r, s = decode_dss_signature(der)
    raw = r.to_bytes(32, "big") + s.to_bytes(32, "big")
    token = f"{signing_input}.{b64u(raw)}"
    if len(_APNS_JWT_CACHE) >= 16:
        _APNS_JWT_CACHE.clear()
    _APNS_JWT_CACHE[cache_key] = (issue, token)
    return token


def _b64u_json(value: dict[str, object]) -> str:
    raw = json.dumps(value, separators=(",", ":"), sort_keys=True).encode()
    return b64u(raw)


async def _send_apns(
    config: dict[str, str], token: str, envelope: dict[str, object]
) -> httpx.Response:
    base = config.get("base_url", "https://api.push.apple.com").rstrip("/")
    jwt = _apns_jwt(config)
    payload = {
        "aps": {"alert": {"title": "Sevn", "body": "New message"}, "mutable-content": 1},
        "sevn": envelope,
    }
    async with httpx.AsyncClient(http2=True, timeout=10.0) as client:
        return await client.post(
            f"{base}/3/device/{token}",
            headers={
                "authorization": f"bearer {jwt}",
                "apns-topic": config.get("topic", ""),
                "apns-push-type": "alert",
                "content-type": "application/json",
            },
            json=payload,
        )


async def _send_apns_live_activity(
    config: dict[str, str], token: str, activity: dict[str, object]
) -> httpx.Response:
    base = config.get("base_url", "https://api.push.apple.com").rstrip("/")
    jwt = _apns_jwt(config)
    topic = config.get("live_activity_topic", "")
    if not topic:
        base_topic = config.get("topic", "")
        topic = (
            f"{base_topic}.push-type.liveactivity"
            if base_topic
            else "bot.sevn.app.push-type.liveactivity"
        )
    payload = {
        "aps": {
            "timestamp": activity["timestamp"],
            "event": activity["event"],
            "content-state": activity["content_state"],
            "stale-date": activity["stale_date"],
        },
        "sevn": activity["envelope"],
    }
    async with httpx.AsyncClient(http2=True, timeout=10.0) as client:
        return await client.post(
            f"{base}/3/device/{token}",
            headers={
                "authorization": f"bearer {jwt}",
                "apns-topic": topic,
                "apns-push-type": "liveactivity",
                "apns-priority": str(activity["priority"]),
                "content-type": "application/json",
            },
            json=payload,
        )


def _apns_failure_reason(response: httpx.Response) -> str | None:
    content = response.content
    if not content or len(content) > MAX_APNS_ERROR_BODY:
        return None
    try:
        parsed = json.loads(content.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(parsed, dict):
        return None
    reason = parsed.get("reason")
    return reason if isinstance(reason, str) else None


def _apns_host_status(status: int, reason: str | None) -> int:
    if status == 410:
        return 410
    if status == 400 and reason == "BadDeviceToken":
        return 410
    return 502


def create_app(
    *,
    db_path: Path | None = None,
    turn_secret: str | None = None,
    turn_urls: tuple[str, ...] | None = None,
    apns: dict[str, str] | None = None,
) -> FastAPI:
    db = Path(db_path or os.environ.get("SEVN_EDGE_DB", "/data/edge.sqlite"))
    secret = turn_secret if turn_secret is not None else os.environ.get("TURN_SECRET", "")
    raw_urls = os.environ.get("TURN_URLS", "")
    urls = (
        turn_urls
        if turn_urls is not None
        else tuple(item.strip() for item in raw_urls.split(",") if item.strip())
        or DEFAULT_TURN_URLS
    )
    store = HostStore(db)
    hub = Hub()
    apns_config = apns or {
        "key_p8": os.environ.get("APNS_KEY_P8", ""),
        "key_id": os.environ.get("APNS_KEY_ID", ""),
        "team_id": os.environ.get("APNS_TEAM_ID", ""),
        "topic": os.environ.get("APNS_TOPIC", ""),
        "live_activity_topic": os.environ.get("APNS_LIVE_ACTIVITY_TOPIC", ""),
        "base_url": os.environ.get("APNS_BASE_URL", "https://api.push.apple.com"),
    }
    apns_enabled = bool(
        apns_config.get("key_p8")
        and apns_config.get("key_id")
        and apns_config.get("team_id")
        and apns_config.get("topic")
    )
    configure_logging()
    app = FastAPI()
    app.state.store = store
    app.state.hub = hub

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok", "service": "sevn-edge"}

    @app.websocket("/v1/host/{host_id}")
    async def host_socket(websocket: WebSocket, host_id: str) -> None:
        await websocket.accept()
        host = Host(host_id=host_id, ws=websocket)
        try:
            try:
                async with asyncio.timeout(HOST_AUTH_TIMEOUT_S):
                    first_raw = await websocket.receive_text()
            except TimeoutError:
                await _safe_close(websocket, 4001, "unauthorized")
                return
            if _ws_frame_too_large(first_raw):
                await _safe_close(websocket, 1009, "message_too_big")
                return
            first = _parse_object(first_raw)
            if (
                first is None
                or first.get("t") != "hello"
                or first.get("host_id") != host_id
                or not isinstance(first.get("ts"), int)
                or not isinstance(first.get("sig"), str)
            ):
                await _safe_close(websocket, 4001, "unauthorized")
                return
            ts = int(first["ts"])
            pubkey = store.get(host_id)
            if (
                pubkey is None
                or not skew_ok(ts)
                or not verify_ed25519(
                    pubkey, f"sevn-v1|edge|{host_id}{ts}".encode(), str(first["sig"])
                )
            ):
                await _safe_close(websocket, 4001, "unauthorized")
                return
            if not await asyncio.to_thread(store.accept_hello_ts, host_id, ts):
                await _safe_close(websocket, 4001, "unauthorized")
                return
            await hub.register(host)
            log_event("host.authenticated", host_id=host_id)
            await host.send({"t": "hello.ok"})
            while True:
                raw = await websocket.receive_text()
                if _ws_frame_too_large(raw):
                    await _safe_close(websocket, 1009, "message_too_big")
                    return
                frame = _parse_object(raw)
                if frame is None:
                    continue
                await _on_host_frame(host, frame)
        except WebSocketDisconnect:
            pass
        finally:
            await hub.remove(host)

    @app.options("/v1/turn")
    async def turn_preflight() -> Response:
        return Response(
            status_code=204,
            headers={
                "Access-Control-Allow-Origin": "*",
                "Access-Control-Allow-Methods": "POST, OPTIONS",
                "Access-Control-Allow-Headers": "content-type",
            },
        )

    @app.websocket("/v1/peer/{host_id}")
    async def peer_socket(websocket: WebSocket, host_id: str) -> None:
        await websocket.accept()
        host = hub.host(host_id)
        peer: Peer | None = None
        try:
            try:
                async with asyncio.timeout(HOST_AUTH_TIMEOUT_S):
                    first_raw = await websocket.receive_text()
            except TimeoutError:
                await _safe_close(websocket, 4001, "unauthorized")
                return
            if _ws_frame_too_large(first_raw):
                await _safe_close(websocket, 1009, "message_too_big")
                return
            first = _parse_object(first_raw)
            if first is not None and first.get("t") == "pair.hello":
                await _handle_pair_peer(hub, host, websocket, first, first_raw)
                return
            if (
                first is None
                or first.get("t") != "hello"
                or not isinstance(first.get("device_id"), str)
            ):
                await _safe_close(websocket, 4001, "unauthorized")
                return
            if host is None:
                await _safe_close(websocket, 1011, "host_offline")
                return
            client_key = _client_key(_client_address(websocket))
            pending = [item for item in host.peers.values() if not item.accepted]
            pending_for_client = sum(1 for item in pending if item.client_key == client_key)
            pending_for_client += sum(
                1 for item in host.pairs.values() if item.client_key == client_key
            )
            if (
                pending_for_client >= MAX_PENDING_PEERS_PER_CLIENT
                or len(pending) + len(host.pairs) >= MAX_PENDING_PEERS_PER_HOST
                or not host.allow_peer_hello(client_key)
            ):
                await _safe_close(websocket, 1011, "busy")
                return
            peer = Peer(
                id=f"peer_{uuid.uuid4()}",
                client_key=client_key,
                device_id=str(first["device_id"]),
                ws=websocket,
            )

            async def expire_pending() -> None:
                await asyncio.sleep(PEER_ACCEPT_TIMEOUT_S)
                if not peer.accepted:
                    await _safe_close(websocket, 4001, "unauthorized")

            peer.accept_task = asyncio.create_task(expire_pending())
            host.peers[peer.id] = peer
            await host.send({"t": "peer.hello", "peer": peer.id, "hello": first})
            while True:
                raw = await websocket.receive_text()
                if _ws_frame_too_large(raw):
                    await _safe_close(websocket, 1009, "message_too_big")
                    return
                frame = _parse_object(raw)
                if frame is None:
                    continue
                if not peer.accepted:
                    peer.pending_bytes += len(raw)
                    if (
                        len(peer.pending) >= MAX_PENDING_PEER_FRAMES
                        or peer.pending_bytes > MAX_PENDING_PEER_BYTES
                    ):
                        await _safe_close(websocket, 4001, "unauthorized")
                        return
                    peer.pending.append(frame)
                    continue
                await host.send({"t": "signal", "peer": peer.id, "signal": frame})
        except WebSocketDisconnect:
            pass
        finally:
            if peer is not None and peer.accept_task is not None:
                peer.accept_task.cancel()
            if host is not None and peer is not None:
                host.peers.pop(peer.id, None)
                with suppress(Exception):
                    await host.send({"t": "peer.gone", "peer": peer.id})

    def cors_json(body: dict[str, object], status_code: int = 200) -> JSONResponse:
        return JSONResponse(
            body,
            status_code=status_code,
            headers={
                "Access-Control-Allow-Origin": "*",
                "Access-Control-Allow-Methods": "POST, OPTIONS",
                "Access-Control-Allow-Headers": "content-type",
            },
        )

    @app.post("/v1/turn")
    async def turn(request: Request) -> JSONResponse:
        try:
            raw = await _read_limited_body(request, MAX_TURN_BODY)
        except BodyTooLarge:
            return cors_json({"error": "body_too_large"}, 413)
        host_id = verify_host_http(store, request.headers, raw)
        if host_id is not None:
            if secret == "":
                return cors_json({"error": "turn_unavailable"}, 503)
            log_event("turn.issued", host_id=host_id, status=200)
            return cors_json(mint_turn(secret, urls, host_id, "host"))
        try:
            body = json.loads(raw.decode("utf-8"))
        except ValueError:
            return cors_json({"error": "invalid_params"}, 400)
        if not isinstance(body, dict):
            return cors_json({"error": "invalid_params"}, 400)
        host_id = body.get("host_id")
        device_id = body.get("device_id")
        if (
            not isinstance(host_id, str)
            or not isinstance(device_id, str)
            or not host_id
            or not device_id
        ):
            return cors_json({"error": "invalid_params"}, 400)
        if not hub.known_peer(host_id, device_id):
            return cors_json({"error": "unknown_peer"}, 403)
        if secret == "":
            return cors_json({"error": "turn_unavailable"}, 503)
        log_event("turn.issued", host_id=host_id, status=200)
        return cors_json(mint_turn(secret, urls, host_id, device_id))

    @app.post("/v1/push")
    async def push(request: Request) -> JSONResponse:
        try:
            raw = await _read_limited_body(request, MAX_PUSH_BODY)
        except BodyTooLarge:
            return JSONResponse({"error": "body_too_large"}, status_code=413)
        host_id = verify_host_http(store, request.headers, raw)
        if host_id is None:
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        try:
            payload = json.loads(raw.decode("utf-8"))
        except ValueError:
            return JSONResponse({"error": "invalid_envelope"}, status_code=400)
        is_activity = isinstance(payload, dict) and payload.get("kind") == "activity"
        activity = parse_activity_push(payload) if is_activity else None
        if is_activity:
            if activity is None:
                return JSONResponse({"error": "invalid_envelope"}, status_code=400)
        elif not validate_push(payload):
            return JSONResponse({"error": "invalid_envelope"}, status_code=400)
        if apns_enabled:
            token = payload.get("token") if isinstance(payload, dict) else None
            if not isinstance(token, str) or token == "":
                return JSONResponse({"error": "missing_token"}, status_code=400)
            envelope = payload.get("envelope") if isinstance(payload, dict) else None
            try:
                if activity is not None:
                    response = await _send_apns_live_activity(apns_config, token, activity)
                else:
                    response = await _send_apns(
                        apns_config, token, envelope if isinstance(envelope, dict) else {}
                    )
            except (httpx.HTTPError, OSError, ValueError):
                log_event("push.apns_failed", host_id=host_id, status=502)
                return JSONResponse({"error": "apns_failed"}, status_code=502)
            if response.status_code >= 400:
                reason = _apns_failure_reason(response)
                fields: dict[str, object] = {
                    "host_id": host_id,
                    "status": response.status_code,
                }
                if reason in APNS_KNOWN_REASONS:
                    fields["reason"] = reason
                log_event("push.apns_failed", **fields)
                status_code = _apns_host_status(response.status_code, reason)
                return JSONResponse({"error": "apns_failed"}, status_code=status_code)
        log_event("push.queued", host_id=host_id, status=202)
        return JSONResponse({"queued": True}, status_code=202)

    @app.post("/v1/hooks/{host_id}/{route_id}")
    async def hooks(host_id: str, route_id: str, request: Request) -> Response:
        try:
            raw = await _read_limited_body(request, MAX_HOOK_BODY)
        except BodyTooLarge:
            return JSONResponse({"error": "body_too_large"}, status_code=413)
        host = hub.host(host_id)
        if host is None:
            return JSONResponse({"error": "host_offline"}, status_code=503)
        if len(host.pending) >= MAX_PENDING_REQUESTS_PER_HOST:
            return JSONResponse({"error": "host_busy"}, status_code=503)
        headers = {}
        for name in ("X-Sevn-Delivery", "X-Sevn-Signature"):
            value = request.headers.get(name)
            if value is not None:
                headers[name] = value
        request_id = f"req_{uuid.uuid4()}"
        deadline = time.monotonic() + HOOK_TIMEOUT_S
        future = hub.register_wait(host, request_id)
        try:
            try:
                await asyncio.wait_for(
                    host.send(
                        {
                            "t": "hook",
                            "id": request_id,
                            "route_id": route_id,
                            "headers": headers,
                            "body": to_std_base64(raw),
                        }
                    ),
                    timeout=max(0.0, deadline - time.monotonic()),
                )
            except TimeoutError:
                return JSONResponse({"error": "host_timeout"}, status_code=504)
            except (WebSocketDisconnect, RuntimeError, OSError):
                return JSONResponse({"error": "host_offline"}, status_code=503)
            frame = await hub.wait_for_future(
                host,
                request_id,
                future,
                max(0.0, deadline - time.monotonic()),
            )
        finally:
            host.pending.pop(request_id, None)
            if not future.done():
                future.cancel()
        if frame.get("t") == "timeout":
            return JSONResponse({"error": "host_timeout"}, status_code=504)
        status = frame.get("status")
        code = status if isinstance(status, int) and 100 <= status <= 599 else 502
        body = frame.get("body")
        log_event("hook.forwarded", host_id=host_id, route_id=route_id, status=code)
        return Response(content=body if isinstance(body, str) else "", status_code=code)

    @app.get("/v1/presence/{host_id}")
    async def presence(host_id: str, request: Request) -> JSONResponse:
        query = validate_presence(request.query_params)
        if query is None:
            return JSONResponse({"error": "invalid_signature"}, status_code=401)
        host = hub.host(host_id)
        if host is None:
            return JSONResponse({"error": "host_offline"}, status_code=503)
        if len(host.pending) >= MAX_PENDING_REQUESTS_PER_HOST:
            return JSONResponse({"error": "host_busy"}, status_code=503)
        device_id, ts, nonce, sig = query
        request_id = f"pres_{uuid.uuid4()}"
        deadline = time.monotonic() + PRESENCE_TIMEOUT_S
        future = hub.register_wait(host, request_id)
        try:
            try:
                await asyncio.wait_for(
                    host.send(
                        {
                            "t": "presence.query",
                            "id": request_id,
                            "device_id": device_id,
                            "ts": ts,
                            "nonce": nonce,
                            "sig": sig,
                        }
                    ),
                    timeout=max(0.0, deadline - time.monotonic()),
                )
            except TimeoutError:
                return JSONResponse({"error": "host_timeout"}, status_code=504)
            except (WebSocketDisconnect, RuntimeError, OSError):
                return JSONResponse({"error": "host_offline"}, status_code=503)
            frame = await hub.wait_for_future(
                host,
                request_id,
                future,
                max(0.0, deadline - time.monotonic()),
            )
        finally:
            host.pending.pop(request_id, None)
            if not future.done():
                future.cancel()
        if frame.get("t") == "timeout":
            return JSONResponse({"error": "host_timeout"}, status_code=504)
        return JSONResponse({"online": frame.get("online") is True, "host_id": host_id})

    return app


async def _reject_pair(ws: WebSocket) -> None:
    with suppress(Exception):
        await ws.send_text(json.dumps({"t": "pair.reject"}))
    await _safe_close(ws, 4001, "unauthorized")


async def _notify_pair(host: Host, kind: str, peer: str) -> None:
    with suppress(Exception):
        await host.send({"t": kind, "peer": peer})


async def _handle_pair_peer(
    hub: Hub,
    host: Host | None,
    websocket: WebSocket,
    frame: dict[str, object],
    raw: str,
) -> None:
    valid = (
        isinstance(frame.get("pair_id"), str)
        and bool(frame.get("pair_id"))
        and len(str(frame.get("pair_id"))) <= 128
        and isinstance(frame.get("nonce"), str)
        and bool(frame.get("nonce"))
        and len(str(frame.get("nonce"))) <= 128
        and isinstance(frame.get("ct"), str)
        and bool(frame.get("ct"))
        and len(str(frame.get("ct"))) <= 16 * 1024
    )
    if host is None or not valid:
        await _reject_pair(websocket)
        return
    client_key = _client_key(_client_address(websocket))
    pending = [item for item in host.peers.values() if not item.accepted]
    pending_for_client = sum(1 for item in pending if item.client_key == client_key)
    pending_for_client += sum(1 for item in host.pairs.values() if item.client_key == client_key)
    if (
        pending_for_client >= MAX_PENDING_PEERS_PER_CLIENT
        or len(pending) + len(host.pairs) >= MAX_PENDING_PEERS_PER_HOST
        or not host.allow_peer_hello(client_key)
    ):
        await _safe_close(websocket, 1011, "busy")
        return
    pair = PairRequest(id=f"peer_{uuid.uuid4()}", client_key=client_key, ws=websocket)

    async def expire() -> None:
        await asyncio.sleep(PEER_ACCEPT_TIMEOUT_S)
        if host.pairs.get(pair.id) is pair:
            host.pairs.pop(pair.id, None)
            await _notify_pair(host, "pair.cancel", pair.id)
            await _reject_pair(websocket)

    pair.task = asyncio.create_task(expire())
    host.pairs[pair.id] = pair
    try:
        await host.send({"t": "pair.hello", "peer": pair.id, "hello": frame})
        while True:
            raw_next = await websocket.receive_text()
            if _ws_frame_too_large(raw_next):
                await _safe_close(websocket, 1009, "message_too_big")
                return
            # Pairing peers never signal or become accepted; any extra frame is refused.
            await _reject_pair(websocket)
            return
    except WebSocketDisconnect:
        pass
    finally:
        if host.pairs.pop(pair.id, None) is pair:
            await _notify_pair(host, "pair.cancel", pair.id)
        if pair.task is not None:
            pair.task.cancel()


def _parse_object(raw: str) -> dict[str, object] | None:
    try:
        parsed = json.loads(raw)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


async def _on_host_frame(host: Host, frame: dict[str, object]) -> None:
    kind = frame.get("t")
    if kind in ("pair.paired", "pair.reject"):
        peer = str(frame.get("peer"))
        pair = host.pairs.pop(peer, None)
        if pair is None:
            if kind == "pair.paired":
                await _notify_pair(host, "pair.cancel", peer)
            return
        if pair.task is not None:
            pair.task.cancel()
        if (
            kind == "pair.paired"
            and isinstance(frame.get("ct"), str)
            and bool(frame.get("ct"))
            and isinstance(frame.get("sig"), str)
            and bool(frame.get("sig"))
        ):
            delivered = True
            try:
                await pair.ws.send_text(
                    json.dumps({"t": "pair.paired", "ct": frame["ct"], "sig": frame["sig"]})
                )
            except (WebSocketDisconnect, RuntimeError, OSError):
                delivered = False
            if delivered:
                await _notify_pair(host, "pair.delivered", pair.id)
                await _safe_close(pair.ws, 1000, "paired")
            else:
                await _notify_pair(host, "pair.cancel", pair.id)
                await _reject_pair(pair.ws)
        else:
            if kind == "pair.paired":
                await _notify_pair(host, "pair.cancel", pair.id)
            await _reject_pair(pair.ws)
        return
    if kind == "peer.close":
        peer_id = frame.get("peer")
        peer = host.peers.get(str(peer_id))
        if peer is None:
            return
        if peer.accept_task is not None:
            peer.accept_task.cancel()
            peer.accept_task = None
        host.peers.pop(peer.id, None)
        raw_code = frame.get("code")
        code = (
            raw_code
            if isinstance(raw_code, int)
            and not isinstance(raw_code, bool)
            and 1000 <= raw_code <= 4999
            else 1000
        )
        raw_reason = frame.get("reason")
        reason = raw_reason[:120] if isinstance(raw_reason, str) and raw_reason else "closed"
        await _safe_close(peer.ws, code, reason)
        return
    if kind in ("peer.accept", "peer.reject", "peer.retry"):
        peer_id = frame.get("peer")
        peer = host.peers.get(str(peer_id))
        if peer is None:
            return
        if peer.accept_task is not None:
            peer.accept_task.cancel()
            peer.accept_task = None
        if kind == "peer.accept":
            peer.accepted = True
            with suppress(Exception):
                await peer.ws.send_text(json.dumps({"t": "peer.accepted"}))
            queued = list(peer.pending)
            peer.pending.clear()
            for signal in queued:
                await host.send({"t": "signal", "peer": peer.id, "signal": signal})
        else:
            host.peers.pop(peer.id, None)
            if kind == "peer.retry":
                with suppress(Exception):
                    await peer.ws.send_text(json.dumps({"t": "peer.retry"}))
                await _safe_close(peer.ws, 1011, "retry")
            else:
                with suppress(Exception):
                    await peer.ws.send_text(json.dumps({"t": "peer.rejected"}))
                await _safe_close(peer.ws, 4001, "unauthorized")
        return
    if kind == "signal":
        peer = host.peers.get(str(frame.get("peer")))
        if peer is None or not peer.accepted:
            return
        signal = frame.get("signal")
        if isinstance(signal, dict):
            with suppress(Exception):
                await peer.ws.send_text(json.dumps(signal))
        return
    if kind in ("hook.response", "presence.result"):
        request_id = frame.get("id")
        future = host.pending.get(str(request_id))
        if future is not None and not future.done():
            future.set_result(frame)


def configure_logging() -> None:
    logging.config.dictConfig(
        {
            "version": 1,
            "disable_existing_loggers": False,
            "formatters": {"plain": {"format": "%(message)s"}},
            "handlers": {
                "stderr": {
                    "class": "logging.StreamHandler",
                    "formatter": "plain",
                }
            },
            "loggers": {"sevn_edge": {"handlers": ["stderr"], "level": "INFO"}},
        }
    )
