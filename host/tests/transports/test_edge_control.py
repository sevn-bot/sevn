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
from support.pairing import b64u, call, new_device, op_id, owner_client, pair_device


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


def test_parse_turn_credentials_accepts_cloudflare_realtime_forms() -> None:
    username = "g26b1074e1.ASucXudeOkXwNPKp1ohmEDV8jAieB4b3c6m3t9dVTP8OUepixHMob9HYdQfAFRCKi9CClG4"
    urls = [
        "turn:turn.cloudflare.com:3478?transport=udp",
        "turn:turn.cloudflare.com:3478?transport=tcp",
        "turns:turn.cloudflare.com:5349?transport=tcp",
        "turn:turn.cloudflare.com:443?transport=udp",
        "turn:turn.cloudflare.com:80?transport=tcp",
        "turns:turn.cloudflare.com:443?transport=tcp",
    ]
    good = {
        "urls": urls,
        "username": username,
        "credential": "credential",
        "ttl": 3600,
    }
    assert edge.parse_turn_credentials(good) == good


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


async def test_link_supervisor_pair_hello_returns_sealed_response(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.config import Settings
    from sevn.paths import Paths
    from sevn.transports import link as link_transport
    from support.pair_edge import build_hello, open_response
    from support.pairing import start_pairing

    stack, host, _device = await _paired(tmp_path, monkeypatch)
    try:
        owner = await owner_client(host)
        started = await start_pairing(owner, scope="member")
        device = new_device()
        fields = {
            "device_pubkey_ed25519": device.pubkey,
            "device_name": "Phone",
            "platform": "web",
        }
        nonce = secrets.token_bytes(32)
        hello = build_hello(started["ticket"], host.hub.identity.host_id, fields, nonce=nonce)
        supervisor = link_transport.LinkSupervisor(
            paths=Paths.from_env(), hub=host.hub, settings=Settings()
        )
        sent: list[tuple[int, dict[str, object]]] = []

        async def capture(kind_code: int, data: dict[str, object]) -> None:
            sent.append((kind_code, data))

        monkeypatch.setattr(supervisor, "_send_frame", capture)
        await supervisor._on_edge_request(
            {"id": "c1", "kind": "pair.hello", "payload": {"peer": "pair_1", "hello": hello}}
        )
        assert len(sent) == 1
        kind_code, response = sent[0]
        assert kind_code == link_transport.KIND_EDGE_RESPONSE
        assert response["id"] == "c1" and response["kind"] == "pair.hello"
        payload = response["payload"]
        assert isinstance(payload, dict) and payload.get("ok") is True
        parsed = open_response(
            {"ct": payload["ct"], "sig": payload["sig"]},
            started["ticket"],
            host.hub.identity.host_id,
            nonce,
            host.hub.identity.public_key,
        )
        assert parsed["host_id"] == host.hub.identity.host_id
        assert parsed["scope"] == "member"
        sent.clear()
        await supervisor._on_edge_request(
            {"id": "c1d", "kind": "pair.delivered", "payload": {"peer": "pair_1"}}
        )
        assert sent == [
            (
                link_transport.KIND_EDGE_RESPONSE,
                {"id": "c1d", "kind": "pair.delivered", "payload": {"ok": True}},
            )
        ]
        # A replayed request gets the same generic refusal payload.
        sent.clear()
        await supervisor._on_edge_request(
            {"id": "c2", "kind": "pair.hello", "payload": {"peer": "pair_2", "hello": hello}}
        )
        # A malformed frame is also always answered with the generic refusal.
        await supervisor._on_edge_request(
            {
                "id": "c3",
                "kind": "pair.hello",
                "payload": {"peer": "pair_3", "hello": {"pair_id": "pair-\u00e9"}},
            }
        )
        # An unexpected pairing failure is refused too, never dropping the response.
        from sevn.identity import pairing

        async def boom(*_args: object, **_kwargs: object) -> object:
            raise RuntimeError("boom")

        monkeypatch.setattr(pairing, "complete_edge", boom)
        await supervisor._on_edge_request(
            {"id": "c4", "kind": "pair.hello", "payload": {"peer": "pair_4", "hello": {}}}
        )
        assert sent == [
            (
                link_transport.KIND_EDGE_RESPONSE,
                {
                    "id": "c2",
                    "kind": "pair.hello",
                    "payload": {"ok": False},
                },
            ),
            (
                link_transport.KIND_EDGE_RESPONSE,
                {
                    "id": "c3",
                    "kind": "pair.hello",
                    "payload": {"ok": False},
                },
            ),
            (
                link_transport.KIND_EDGE_RESPONSE,
                {
                    "id": "c4",
                    "kind": "pair.hello",
                    "payload": {"ok": False},
                },
            ),
        ]
    finally:
        await stack.aclose()


async def test_link_supervisor_rolls_back_undelivered_edge_pairs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    from sevn.config import Settings
    from sevn.paths import Paths
    from sevn.transports import link as link_transport
    from support.pair_edge import build_hello
    from support.pairing import start_pairing

    stack, host, _device = await _paired(tmp_path, monkeypatch)
    try:
        owner = await owner_client(host)
        started = await start_pairing(owner, scope="member")
        fields = {
            "device_pubkey_ed25519": new_device().pubkey,
            "device_name": "Phone",
            "platform": "web",
        }
        hello = build_hello(
            started["ticket"],
            host.hub.identity.host_id,
            fields,
            nonce=secrets.token_bytes(32),
        )
        supervisor = link_transport.LinkSupervisor(
            paths=Paths.from_env(), hub=host.hub, settings=Settings()
        )
        sent: list[tuple[int, dict[str, object]]] = []

        async def capture(kind_code: int, data: dict[str, object]) -> None:
            sent.append((kind_code, data))

        monkeypatch.setattr(supervisor, "_send_frame", capture)
        monkeypatch.setattr(link_transport, "EDGE_PAIR_DELIVERY_TIMEOUT_S", 0.05)
        await supervisor._on_edge_request(
            {"id": "p1", "kind": "pair.hello", "payload": {"peer": "pair_c", "hello": hello}}
        )
        assert isinstance(sent[-1][1]["payload"], dict)
        assert cast("dict[str, object]", sent[-1][1]["payload"]).get("ok") is True
        assert len(await device_service.list_devices()) == 2
        # Cancellation rolls back the committed device and frees the ticket.
        await supervisor._on_edge_request(
            {"id": "p2", "kind": "pair.cancel", "payload": {"peer": "pair_c"}}
        )
        assert len(await device_service.list_devices()) == 1
        # Replaying the identical hello is refused; a new request nonce is required.
        sent.clear()
        await supervisor._on_edge_request(
            {"id": "p2r", "kind": "pair.hello", "payload": {"peer": "pair_r", "hello": hello}}
        )
        assert cast("dict[str, object]", sent[-1][1]["payload"]).get("ok") is False
        assert len(await device_service.list_devices()) == 1
        # A genuine retry with a new nonce arms and then times out.
        hello_t = build_hello(
            started["ticket"],
            host.hub.identity.host_id,
            fields,
            nonce=secrets.token_bytes(32),
        )
        sent.clear()
        await supervisor._on_edge_request(
            {"id": "p3", "kind": "pair.hello", "payload": {"peer": "pair_t", "hello": hello_t}}
        )
        assert len(await device_service.list_devices()) == 2
        await asyncio.sleep(0.2)
        assert len(await device_service.list_devices()) == 1
        # A delivered response keeps the device past the delivery deadline.
        hello_d = build_hello(
            started["ticket"],
            host.hub.identity.host_id,
            fields,
            nonce=secrets.token_bytes(32),
        )
        sent.clear()
        await supervisor._on_edge_request(
            {"id": "p4", "kind": "pair.hello", "payload": {"peer": "pair_d", "hello": hello_d}}
        )
        await supervisor._on_edge_request(
            {"id": "p5", "kind": "pair.delivered", "payload": {"peer": "pair_d"}}
        )
        await asyncio.sleep(0.2)
        assert len(await device_service.list_devices()) == 2
        # A link send failure also rolls the committed device back.
        started = await start_pairing(owner, scope="member")
        hello_fail = build_hello(
            started["ticket"],
            host.hub.identity.host_id,
            fields,
            nonce=secrets.token_bytes(32),
        )

        async def down(*_args: object, **_kwargs: object) -> None:
            raise link_transport.LinkUnavailable("down")

        monkeypatch.setattr(supervisor, "_send_frame", down)
        await supervisor._on_edge_request(
            {"id": "p6", "kind": "pair.hello", "payload": {"peer": "pair_f", "hello": hello_fail}}
        )
        assert len(await device_service.list_devices()) == 2
    finally:
        await stack.aclose()


async def test_link_supervisor_refuses_a_peer_id_that_is_already_pairing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    from sevn.config import Settings
    from sevn.paths import Paths
    from sevn.transports import link as link_transport
    from support.pair_edge import build_hello
    from support.pairing import start_pairing

    stack, host, _device = await _paired(tmp_path, monkeypatch)
    try:
        owner = await owner_client(host)
        supervisor = link_transport.LinkSupervisor(
            paths=Paths.from_env(), hub=host.hub, settings=Settings()
        )
        sent: list[dict[str, object]] = []

        async def capture(_kind_code: int, data: dict[str, object]) -> None:
            sent.append(cast("dict[str, object]", data["payload"]))

        monkeypatch.setattr(supervisor, "_send_frame", capture)
        monkeypatch.setattr(link_transport, "EDGE_PAIR_DELIVERY_TIMEOUT_S", 0.3)
        before = {device.id for device in await device_service.list_devices()}

        async def hello(request_id: str, name: str) -> None:
            started = await start_pairing(owner, scope="member")
            frame = build_hello(
                started["ticket"],
                host.hub.identity.host_id,
                {
                    "device_pubkey_ed25519": new_device().pubkey,
                    "device_name": name,
                    "platform": "web",
                },
                nonce=secrets.token_bytes(32),
            )
            await supervisor._on_edge_request(
                {
                    "id": request_id,
                    "kind": "pair.hello",
                    "payload": {"peer": "pair_same", "hello": frame},
                }
            )

        async def new_names() -> list[str]:
            devices = await device_service.list_devices()
            return [device.name for device in devices if device.id not in before]

        await hello("s1", "First")
        await hello("s2", "Second")
        # The reused id is refused and undone at once; the first pairing is untouched.
        assert [payload["ok"] for payload in sent] == [True, False]
        assert await new_names() == ["First"]
        # The first pairing still owns its deadline.
        await asyncio.sleep(0.8)
        assert await new_names() == []
        # A settled id can pair again, and an old timer never ends the newer pairing.
        await hello("s3", "Third")
        await supervisor._on_edge_request(
            {"id": "s4", "kind": "pair.delivered", "payload": {"peer": "pair_same"}}
        )
        await asyncio.sleep(0.8)
        assert await new_names() == ["Third"]
    finally:
        await stack.aclose()


@pytest.mark.parametrize("ending", ["deadline", "stop", "delivered"])
async def test_link_supervisor_settles_an_edge_pair_when_the_link_drops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ending: str
) -> None:
    import asyncio

    from sevn.config import Settings
    from sevn.identity import pairing
    from sevn.paths import Paths
    from sevn.transports import link as link_transport
    from support.pair_edge import build_hello
    from support.pairing import start_pairing

    stack, host, _device = await _paired(tmp_path, monkeypatch)
    try:
        owner = await owner_client(host)
        started = await start_pairing(owner, scope="member")
        hello = build_hello(
            started["ticket"],
            host.hub.identity.host_id,
            {
                "device_pubkey_ed25519": new_device().pubkey,
                "device_name": "Phone",
                "platform": "web",
            },
            nonce=secrets.token_bytes(32),
        )
        supervisor = link_transport.LinkSupervisor(
            paths=Paths.from_env(), hub=host.hub, settings=Settings()
        )

        async def capture(_kind_code: int, _data: dict[str, object]) -> None:
            return None

        monkeypatch.setattr(supervisor, "_send_frame", capture)
        monkeypatch.setattr(
            link_transport, "EDGE_PAIR_DELIVERY_TIMEOUT_S", 0.3 if ending == "deadline" else 30
        )
        reached = asyncio.Event()
        resume = asyncio.Event()

        # Hold the step at the point where the database and the bookkeeping disagree.
        held = "confirm_edge" if ending == "delivered" else "_paired_for"
        real = getattr(pairing, held)

        async def hold(*args: Any, **kwargs: Any) -> Any:
            reached.set()
            await resume.wait()
            return await real(*args, **kwargs)

        monkeypatch.setattr(pairing, held, hold)

        async def drop_link_during(request: dict[str, object]) -> None:
            task = asyncio.create_task(supervisor._on_edge_request(request))
            await asyncio.wait_for(reached.wait(), 5)
            assert len(await device_service.list_devices()) == 2
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        request: dict[str, object] = {
            "id": "d1",
            "kind": "pair.hello",
            "payload": {"peer": "pair_d", "hello": hello},
        }
        if ending == "delivered":
            await supervisor._on_edge_request(request)
            await drop_link_during(
                {"id": "d2", "kind": "pair.delivered", "payload": {"peer": "pair_d"}}
            )
        else:
            await drop_link_during(request)
        resume.set()
        if ending == "deadline":
            await asyncio.sleep(0.8)
        else:
            await supervisor.stop()
        if ending == "delivered":
            # The confirmation was stored, so a restart keeps the device.
            assert await pairing.recover_pending_edges(identity=host.hub.identity) == 0
            assert len(await device_service.list_devices()) == 2
        else:
            assert len(await device_service.list_devices()) == 1
    finally:
        await stack.aclose()


async def test_link_supervisor_retries_edge_pair_confirmation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.config import Settings
    from sevn.identity import pairing
    from sevn.paths import Paths
    from sevn.transports import link as link_transport
    from support.pair_edge import build_hello
    from support.pairing import start_pairing

    stack, host, _device = await _paired(tmp_path, monkeypatch)
    try:
        owner = await owner_client(host)
        started = await start_pairing(owner, scope="member")
        hello = build_hello(
            started["ticket"],
            host.hub.identity.host_id,
            {
                "device_pubkey_ed25519": new_device().pubkey,
                "device_name": "Phone",
                "platform": "web",
            },
            nonce=secrets.token_bytes(32),
        )
        supervisor = link_transport.LinkSupervisor(
            paths=Paths.from_env(), hub=host.hub, settings=Settings()
        )
        sent: list[tuple[int, dict[str, object]]] = []

        async def capture(kind_code: int, data: dict[str, object]) -> None:
            sent.append((kind_code, data))

        monkeypatch.setattr(supervisor, "_send_frame", capture)
        monkeypatch.setattr(link_transport, "EDGE_PAIR_SETTLE_RETRY_S", 0)
        real_confirm = pairing.confirm_edge
        calls: list[str] = []

        async def flaky(device_id: str, ticket_id: str, *, identity: Any) -> bool:
            calls.append(device_id)
            if len(calls) == 1:
                raise OSError("database busy")
            return await real_confirm(device_id, ticket_id, identity=identity)

        monkeypatch.setattr(pairing, "confirm_edge", flaky)
        await supervisor._on_edge_request(
            {"id": "r1", "kind": "pair.hello", "payload": {"peer": "pair_r", "hello": hello}}
        )
        await supervisor._on_edge_request(
            {"id": "r2", "kind": "pair.delivered", "payload": {"peer": "pair_r"}}
        )
        assert len(calls) == 2
        assert await pairing.recover_pending_edges(identity=host.hub.identity) == 0
        assert len(await device_service.list_devices()) == 2
    finally:
        await stack.aclose()


async def test_link_supervisor_retries_an_edge_pair_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.config import Settings
    from sevn.identity import pairing
    from sevn.paths import Paths
    from sevn.transports import link as link_transport
    from support.pair_edge import build_hello
    from support.pairing import start_pairing

    stack, host, _device = await _paired(tmp_path, monkeypatch)
    try:
        owner = await owner_client(host)
        started = await start_pairing(owner, scope="member")
        hello = build_hello(
            started["ticket"],
            host.hub.identity.host_id,
            {
                "device_pubkey_ed25519": new_device().pubkey,
                "device_name": "Phone",
                "platform": "web",
            },
            nonce=secrets.token_bytes(32),
        )
        supervisor = link_transport.LinkSupervisor(
            paths=Paths.from_env(), hub=host.hub, settings=Settings()
        )
        sent: list[tuple[int, dict[str, object]]] = []

        async def capture(kind_code: int, data: dict[str, object]) -> None:
            sent.append((kind_code, data))

        monkeypatch.setattr(supervisor, "_send_frame", capture)
        monkeypatch.setattr(link_transport, "EDGE_PAIR_SETTLE_RETRY_S", 0)
        real_rollback = pairing.rollback_edge
        calls: list[str] = []

        async def flaky(device_id: str, ticket_id: str, *, identity: Any) -> bool:
            calls.append(device_id)
            if len(calls) == 1:
                raise OSError("database busy")
            return await real_rollback(device_id, ticket_id, identity=identity)

        monkeypatch.setattr(pairing, "rollback_edge", flaky)
        await supervisor._on_edge_request(
            {"id": "r1", "kind": "pair.hello", "payload": {"peer": "pair_r", "hello": hello}}
        )
        await supervisor._on_edge_request(
            {"id": "r2", "kind": "pair.cancel", "payload": {"peer": "pair_r"}}
        )
        assert len(calls) == 2
        assert len(await device_service.list_devices()) == 1
    finally:
        await stack.aclose()
