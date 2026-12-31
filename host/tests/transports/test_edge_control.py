"""Plan 0080 edge runtime control: peer hello, webhooks, presence and host TURN (D4/D6)."""

from __future__ import annotations

import asyncio
import base64
import secrets
import time
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from sevn.identity import devices as device_service
from sevn.identity import handshake
from sevn.protocol.hub import Hub
from sevn.routines.webhooks import MAX_BODY, WebhookError
from sevn.transports import edge
from support.memory import memory_host, recv_frame, send_frame
from support.pairing import b64u, call, op_id, owner_client, pair_device


async def _paired(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[AsyncExitStack, Any, Any]:
    stack = AsyncExitStack()
    host = await stack.enter_async_context(memory_host(tmp_path, monkeypatch))
    owner = await owner_client(host)
    device = await pair_device(host, owner)
    return stack, host, device


def _peer_hello(host_id: str, device: Any, ts: int) -> dict[str, object]:
    nonce = b64u(secrets.token_bytes(16))
    return {
        "device_id": device.id,
        "ts": ts,
        "nonce": nonce,
        "sig": b64u(device.key.sign(handshake.peer_hello_message(host_id, device.id, ts, nonce))),
    }


async def test_peer_hello_accepts_only_live_signed_device(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stack, host, device = await _paired(tmp_path, monkeypatch)
    try:
        host_id = host.hub.identity.host_id
        ts = int(time.time())
        hello = _peer_hello(host_id, device, ts)
        assert await edge.verify_peer_hello(host_id, hello) is True
        assert await edge.verify_peer_hello(host_id, hello) is False
        assert await edge.verify_peer_hello(host_id, {**hello, "sig": ""}) is False
        assert await edge.verify_peer_hello(host_id, {**hello, "nonce": ""}) is False
        assert await edge.verify_peer_hello(host_id, {**hello, "sig": b64u(b"x" * 64)}) is False
        assert await edge.verify_peer_hello(host_id, {**hello, "ts": ts - 61}) is False
        assert await edge.verify_peer_hello(host_id, {**hello, "device_id": "dev_unknown"}) is False
        await device_service.revoke(device.id, allow_last_owner=True)
        assert await edge.verify_peer_hello(host_id, hello) is False
    finally:
        await stack.aclose()


async def test_presence_accepts_only_live_signed_device(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stack, host, device = await _paired(tmp_path, monkeypatch)
    try:
        host_id = host.hub.identity.host_id
        ts = int(time.time())
        nonce = b64u(secrets.token_bytes(16))
        sig = b64u(device.key.sign(handshake.presence_message(host_id, device.id, ts, nonce)))
        assert await edge.verify_presence(host_id, device.id, ts, nonce, sig) is True
        assert await edge.verify_presence(host_id, device.id, ts, nonce, sig) is False
        assert await edge.verify_presence(host_id, device.id, ts, nonce, "AAAA") is False
        assert await edge.verify_presence(host_id, device.id, ts, "bad", sig) is False
        assert await edge.verify_presence(host_id, device.id, ts - 61, nonce, sig) is False
        assert await edge.verify_presence(host_id, "dev_other", ts, nonce, sig) is False
        await device_service.revoke(device.id, allow_last_owner=True)
        fresh_nonce = b64u(secrets.token_bytes(16))
        fresh_sig = b64u(
            device.key.sign(handshake.presence_message(host_id, device.id, ts, fresh_nonce))
        )
        assert await edge.verify_presence(host_id, device.id, ts, fresh_nonce, fresh_sig) is False
    finally:
        await stack.aclose()


async def test_edge_hook_uses_signed_acceptance_and_status_mapping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, str, str, bytes]] = []

    async def fake_accept(
        _hub: object, route_id: str, digest: str, delivery: str, raw: bytes
    ) -> str | None:
        calls.append((route_id, digest, delivery, raw))
        return "job_1"

    monkeypatch.setattr(edge, "accept", fake_accept)
    hub = cast("Hub", object())
    raw = b'{"event":"push"}'
    body = base64.b64encode(raw).decode("ascii")
    headers = {"x-sevn-delivery": "delivery-1", "X-Sevn-Signature": "sha256=" + "a" * 64}
    result = await edge.accept_edge_hook(hub, "route_1", headers, body)
    assert result == {"status": 202, "body": '{"job_id":"job_1"}'}
    assert calls == [
        ("route_1", "a" * 64, "delivery-1", raw),
    ]

    async def duplicate(*_args: object) -> None:
        return None

    monkeypatch.setattr(edge, "accept", duplicate)
    assert await edge.accept_edge_hook(hub, "route_1", headers, body) == {
        "status": 200,
        "body": '{"duplicate":true}',
    }

    async def refused(*_args: object) -> str:
        raise WebhookError(401, "invalid_signature")

    monkeypatch.setattr(edge, "accept", refused)
    assert await edge.accept_edge_hook(hub, "route_1", headers, body) == {
        "status": 401,
        "body": '{"error":"invalid_signature"}',
    }
    assert await edge.accept_edge_hook(hub, "", headers, body) == {
        "status": 404,
        "body": '{"error":"not_found"}',
    }
    assert await edge.accept_edge_hook(hub, "r", headers, "!!!") == {
        "status": 400,
        "body": '{"error":"invalid_params"}',
    }
    oversized = base64.b64encode(b"x" * (MAX_BODY + 1)).decode("ascii")
    assert await edge.accept_edge_hook(hub, "r", headers, oversized) == {
        "status": 413,
        "body": '{"error":"body_too_large"}',
    }


async def test_fetch_turn_credentials_signs_request_and_validates_response(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stack, host, _device = await _paired(tmp_path, monkeypatch)
    try:
        identity = host.hub.identity
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(
                200,
                json={
                    "urls": ["turn:localhost:3478?transport=udp"],
                    "username": "1893456000:host:host",
                    "credential": "cred",
                    "ttl": 3600,
                },
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            creds = await edge.fetch_turn_credentials(
                identity, "https://edge.example/", client=client
            )
        assert creds == {
            "urls": ["turn:localhost:3478?transport=udp"],
            "username": "1893456000:host:host",
            "credential": "cred",
            "ttl": 3600,
        }
        assert len(seen) == 1
        request = seen[0]
        assert str(request.url) == "https://edge.example/v1/turn"
        assert request.headers["x-sevn-host"] == identity.host_id
        ts = int(request.headers["x-sevn-ts"])
        message = handshake_b_payload(identity.host_id, ts, request.content)
        Ed25519PublicKey.from_public_bytes(identity.public_key).verify(
            handshake.unb64u(request.headers["x-sevn-sig"]), message
        )

        def failing(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(503, json={"error": "turn_unavailable"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(failing)) as client:
            assert (
                await edge.fetch_turn_credentials(identity, "https://edge.example", client=client)
                is None
            )
    finally:
        await stack.aclose()


def handshake_b_payload(host_id: str, ts: int, body: bytes) -> bytes:
    """Host HTTP auth message as signed for `/v1/turn` and `/v1/push`."""
    import hashlib

    return (
        b"sevn-v1|push|"
        + host_id.encode("ascii")
        + str(ts).encode("ascii")
        + hashlib.sha256(body).hexdigest().encode("ascii")
    )


def test_parse_turn_credentials_rejects_bad_payloads() -> None:
    good = {
        "urls": ["turn:a:3478?transport=udp"],
        "username": "1:host:host",
        "credential": "cred",
        "ttl": 3600,
    }
    assert edge.parse_turn_credentials(good) == good
    for bad in (
        None,
        {},
        {**good, "urls": []},
        {**good, "urls": [""]},
        {**good, "username": ""},
        {**good, "credential": ""},
        {**good, "ttl": 0},
        {**good, "ttl": 3601},
        {**good, "ttl": True},
    ):
        assert edge.parse_turn_credentials(bad) is None


@pytest.mark.parametrize("kind", ["peer.hello", "presence.query"])
async def test_link_supervisor_edge_request_roundtrip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    from sevn.config import Settings
    from sevn.paths import Paths
    from sevn.transports import link as link_transport

    stack, host, device = await _paired(tmp_path, monkeypatch)
    try:
        host_id = host.hub.identity.host_id
        ts = int(time.time())
        if kind == "peer.hello":
            payload = {
                "peer": "peer_1",
                "hello": _peer_hello(host_id, device, ts),
            }
        else:
            nonce = b64u(secrets.token_bytes(16))
            sig = b64u(device.key.sign(handshake.presence_message(host_id, device.id, ts, nonce)))
            payload = {"device_id": device.id, "ts": ts, "nonce": nonce, "sig": sig}
        supervisor = link_transport.LinkSupervisor(
            paths=Paths.from_env(), hub=host.hub, settings=Settings()
        )
        supervisor._edge_url = "https://edge.example"
        sent: list[tuple[int, dict[str, object]]] = []

        async def capture(kind_code: int, data: dict[str, object]) -> None:
            sent.append((kind_code, data))

        monkeypatch.setattr(supervisor, "_send_frame", capture)

        async def fake_turn(*_args: object, **_kwargs: object) -> dict[str, object]:
            return {
                "urls": ["turn:localhost:3478?transport=udp"],
                "username": "1:host:host",
                "credential": "cred",
                "ttl": 3600,
            }

        monkeypatch.setattr(link_transport, "fetch_turn_credentials", fake_turn)
        await supervisor._on_edge_request({"id": "c1", "kind": kind, "payload": payload})
        assert sent == [
            (
                link_transport.KIND_EDGE_RESPONSE,
                {
                    "id": "c1",
                    "kind": kind,
                    "payload": (
                        {
                            "accept": True,
                            "turn": {
                                "urls": ["turn:localhost:3478?transport=udp"],
                                "username": "1:host:host",
                                "credential": "cred",
                                "ttl": 3600,
                            },
                        }
                        if kind == "peer.hello"
                        else {"online": True}
                    ),
                },
            )
        ]
    finally:
        await stack.aclose()


async def test_link_supervisor_marks_turn_fetch_failure_as_retryable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.config import Settings
    from sevn.paths import Paths
    from sevn.transports import link as link_transport

    stack, host, device = await _paired(tmp_path, monkeypatch)
    try:
        host_id = host.hub.identity.host_id
        supervisor = link_transport.LinkSupervisor(
            paths=Paths.from_env(), hub=host.hub, settings=Settings()
        )
        supervisor._edge_url = "https://edge.example"
        sent: list[tuple[int, dict[str, object]]] = []

        async def capture(kind_code: int, data: dict[str, object]) -> None:
            sent.append((kind_code, data))

        async def no_turn(*_args: object, **_kwargs: object) -> dict[str, object] | None:
            return None

        monkeypatch.setattr(supervisor, "_send_frame", capture)
        monkeypatch.setattr(link_transport, "fetch_turn_credentials", no_turn)
        await supervisor._on_edge_request(
            {
                "id": "c1",
                "kind": "peer.hello",
                "payload": {
                    "peer": "peer_1",
                    "hello": _peer_hello(host_id, device, int(time.time())),
                },
            }
        )
        assert sent == [
            (
                link_transport.KIND_EDGE_RESPONSE,
                {
                    "id": "c1",
                    "kind": "peer.hello",
                    "payload": {"accept": False, "retry": True},
                },
            )
        ]
    finally:
        await stack.aclose()


async def test_link_supervisor_rejects_unsigned_peer_hello(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.config import Settings
    from sevn.paths import Paths
    from sevn.transports import link as link_transport

    stack, host, device = await _paired(tmp_path, monkeypatch)
    try:
        supervisor = link_transport.LinkSupervisor(
            paths=Paths.from_env(), hub=host.hub, settings=Settings()
        )
        sent: list[tuple[int, dict[str, object]]] = []

        async def capture(kind_code: int, data: dict[str, object]) -> None:
            sent.append((kind_code, data))

        monkeypatch.setattr(supervisor, "_send_frame", capture)
        await supervisor._on_edge_request(
            {
                "id": "c1",
                "kind": "peer.hello",
                "payload": {
                    "peer": "peer_1",
                    "hello": {"device_id": device.id, "ts": int(time.time()), "sig": ""},
                },
            }
        )
        assert sent == [
            (
                link_transport.KIND_EDGE_RESPONSE,
                {"id": "c1", "kind": "peer.hello", "payload": {"accept": False}},
            )
        ]
    finally:
        await stack.aclose()


@asynccontextmanager
async def _edge_client(host: Any, device: Any) -> AsyncIterator[tuple[Any, Any]]:
    from sevn.protocol.session import Session
    from sevn.transports.memory import pair

    client_fp = handshake.dtls_fingerprint(b"client-edge-cert")
    host_fp = handshake.dtls_fingerprint(b"host-edge-cert")
    client, server = pair()
    session = Session(
        server,
        host.hub,
        token="",
        queue_limit=host.queue_limit,
        loopback=False,
        allowed_hosts=(),
        dtls_fingerprints=(client_fp, host_fp),
    )
    task = asyncio.create_task(session.run())
    try:
        await send_frame(
            client,
            {
                "t": "hello",
                "proto": [1, 1],
                "client": "web",
                "device": device.id,
                "last_seq": 0,
                "caps": [],
            },
        )
        challenge = await recv_frame(client)
        assert challenge["t"] == "challenge", challenge
        nonce = handshake.unb64u(challenge["nonce"])
        auth = handshake.sign_dtls_auth(device.key, nonce, host_fp, client_fp)
        await send_frame(client, {"t": "auth", "device_sig": auth})
        welcome = await recv_frame(client)
        assert welcome["t"] == "welcome", welcome
        yield client, session
    finally:
        await session.close(1000, "done")
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


@asynccontextmanager
async def _screen_host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    # Linux calls its screen "desktop"; these tests ask for the Mac's "host".
    monkeypatch.setattr("sevn.computer.screen.host_platform", lambda: "darwin")
    stack = AsyncExitStack()
    host = await stack.enter_async_context(
        memory_host(tmp_path, monkeypatch, config_extra="[screen]\ntest_pattern = true\n")
    )
    try:
        yield host
    finally:
        await stack.aclose()


@pytest.mark.parametrize("scope", ["member", "read_only"])
async def test_edge_device_without_owner_scope_is_refused_screen_access(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scope: str
) -> None:
    async with _screen_host(tmp_path, monkeypatch) as host:
        owner = await owner_client(host)
        created = await call(
            owner,
            "bots.create",
            {"name": f"Edge {scope}", "op_id": op_id()},
        )
        bot = created["r"]
        device = await pair_device(host, owner, scope=scope)
        async with _edge_client(host, device) as (client, session):
            assert session.scope == scope
            for method, params in (
                (
                    "screen.open",
                    {"bot_id": bot["id"], "source": "host", "mode": "control"},
                ),
                ("screen.snapshot", {"bot_id": bot["id"], "source": "host"}),
                ("screen.control", {"session_id": "scr_missing", "on": True}),
                (
                    "screen.input",
                    {
                        "session_id": "scr_missing",
                        "event": {"t": "move", "x": 0.5, "y": 0.5},
                    },
                ),
                ("screen.close", {"session_id": "scr_missing"}),
            ):
                response = await call(client, method, params)
                assert response["e"]["code"] == "forbidden", (method, response)


async def test_edge_owner_screen_session_ends_on_close_and_device_revocation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.computer import indicator
    from sevn.computer import screen as screen_service
    from sevn.computer.control import is_paused
    from sevn.transports import link as link_transport

    class StubLink:
        enabled = True

        async def screen_attach(self, session: object, attach: bool) -> None:
            return None

    monkeypatch.setattr(link_transport, "active", lambda: StubLink())
    async with _screen_host(tmp_path, monkeypatch) as host:
        owner = await owner_client(host)
        created = await call(
            owner,
            "bots.create",
            {"name": "Edge owner screen", "op_id": op_id()},
        )
        bot = created["r"]
        device = await pair_device(host, owner, scope="owner")
        async with _edge_client(host, device) as (client, session):
            assert session.scope == "owner"
            opened = await call(
                client,
                "screen.open",
                {"bot_id": bot["id"], "source": "host", "mode": "control"},
            )
            session_id = opened["r"]["session_id"]
            assert session_id in screen_service._sessions
            assert is_paused(bot["id"]) is True
            assert any(item["session_id"] == session_id for item in indicator.active())

            closed = await call(client, "screen.close", {"session_id": session_id})
            assert closed["r"]["closed"] is True
            assert session_id not in screen_service._sessions
            assert is_paused(bot["id"]) is False
            assert not any(item["session_id"] == session_id for item in indicator.active())

            reopened = await call(
                client,
                "screen.open",
                {"bot_id": bot["id"], "source": "host", "mode": "control"},
            )
            second = reopened["r"]["session_id"]
            assert second in screen_service._sessions
            assert is_paused(bot["id"]) is True
            revoked = await call(
                owner,
                "devices.revoke",
                {"id": device.id, "op_id": op_id()},
            )
            assert revoked["r"]["revoked_at"] is not None
            assert second not in screen_service._sessions
            assert is_paused(bot["id"]) is False
            assert not any(item["session_id"] == second for item in indicator.active())


async def test_edge_owner_screen_attach_reports_capture_failure_and_round_trips(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.computer import screen as screen_service
    from sevn.config import Settings
    from sevn.paths import Paths
    from sevn.transports import link as link_transport

    async with _screen_host(tmp_path, monkeypatch) as host:
        owner = await owner_client(host)
        created = await call(
            owner,
            "bots.create",
            {"name": "Edge attach", "op_id": op_id()},
        )
        bot = created["r"]
        device = await pair_device(host, owner, scope="owner")
        supervisor = link_transport.LinkSupervisor(
            paths=Paths.from_env(), hub=host.hub, settings=Settings()
        )
        supervisor.enabled = True
        sent: list[tuple[int, dict[str, object]]] = []
        fail_attach = True

        async def fake_send(kind: int, payload: dict[str, object]) -> None:
            sent.append((kind, payload))
            body = payload.get("json")
            if isinstance(body, dict) and body.get("kind") == "screen":
                if body.get("attach") is True:
                    if fail_attach:
                        await supervisor._dispatch(
                            link_transport.KIND_SIGNAL,
                            {
                                "conn_id": payload["conn_id"],
                                "json": {
                                    "kind": "screen",
                                    "request_id": body["request_id"],
                                    "ok": False,
                                    "error": {
                                        "code": "not_available",
                                        "message": "the display is asleep",
                                    },
                                },
                            },
                        )
                    else:
                        await supervisor._dispatch(
                            link_transport.KIND_SIGNAL,
                            {
                                "conn_id": payload["conn_id"],
                                "json": {
                                    "kind": "screen",
                                    "request_id": body["request_id"],
                                    "ok": True,
                                },
                            },
                        )

        monkeypatch.setattr(supervisor, "_send_frame", fake_send)
        previous = link_transport.active()
        link_transport.set_active(supervisor)
        try:
            async with _edge_client(host, device) as (client, session):
                conn_id = "edge_peer_screen"
                supervisor._session_conn[id(session)] = conn_id
                failed = await call(
                    client,
                    "screen.open",
                    {"bot_id": bot["id"], "source": "host", "mode": "view"},
                )
                assert failed["e"]["code"] == "not_available"
                assert failed["e"]["message"] == "the display is asleep"
                assert screen_service._sessions == {}
                assert sent and isinstance(sent[0][1]["json"], dict)
                assert sent[0][1]["conn_id"] == conn_id

                fail_attach = False
                opened = await call(
                    client,
                    "screen.open",
                    {"bot_id": bot["id"], "source": "host", "mode": "view"},
                )
                session_id = opened["r"]["session_id"]
                closed = await call(client, "screen.close", {"session_id": session_id})
                assert closed["r"]["closed"] is True
                assert any(
                    isinstance(payload.get("json"), dict) and payload["json"].get("attach") is False
                    for _, payload in sent
                )
        finally:
            link_transport.set_active(previous)
            await host.hub.close_device(device.id)
