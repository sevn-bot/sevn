# ruff: noqa: S101 - pytest assertions are the test contract
"""Plan 0080 W1.4 — self-hosted edge (FastAPI + coturn compose) parity with the Worker."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import secrets
import shutil
import socket
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from websockets.exceptions import ConnectionClosed
from websockets.sync.client import ClientConnection, connect

ROOT = Path(__file__).resolve().parents[3]
APP_DIR = ROOT / "edge" / "selfhost" / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

HOST_ID = "host_5giyhl5vrqjpbthvtlx5xf2va4"


def b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def unb64u(text_value: str) -> bytes:
    return base64.urlsafe_b64decode(text_value + "=" * (-len(text_value) % 4))


def raw_public(key: Ed25519PrivateKey) -> bytes:
    return key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


def sign(key: Ed25519PrivateKey, message: bytes) -> str:
    return b64u(key.sign(message))


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class EdgeServer:
    def __init__(self, port: int, db: Path, turn_secret: str) -> None:
        self.port = port
        self.db = db
        self.turn_secret = turn_secret
        self.http = f"http://127.0.0.1:{port}"
        self.ws = f"ws://127.0.0.1:{port}"
        self.hello_ts = 0

    def register_host(self, host_id: str, pubkey_b64: str) -> None:
        from store import HostStore

        HostStore(self.db).put(host_id, pubkey_b64)


@contextmanager
def running_edge(tmp_path: Path, apns: dict[str, str] | None = None) -> Iterator[EdgeServer]:
    import uvicorn
    from main import MAX_WS_MESSAGE_BYTES, create_app

    db = tmp_path / "edge.sqlite"
    port = free_port()
    turn_secret = secrets.token_urlsafe(24)
    app = create_app(
        db_path=db,
        turn_secret=turn_secret,
        turn_urls=(
            "turn:turn.example:3478?transport=udp",
            "turn:turn.example:3478?transport=tcp",
        ),
        apns=apns,
    )
    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=port,
        log_level="error",
        ws="websockets",
        proxy_headers=False,
        ws_max_size=MAX_WS_MESSAGE_BYTES,
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            response = httpx.get(f"http://127.0.0.1:{port}/health", timeout=0.2)
            if response.status_code == 200:
                break
        except httpx.HTTPError:
            pass
        time.sleep(0.02)
    else:
        raise AssertionError("selfhost edge did not start")
    try:
        yield EdgeServer(port, db, turn_secret)
    finally:
        server.should_exit = True
        thread.join(timeout=5)


def recv_json(ws: ClientConnection, timeout: float = 3.0) -> dict[str, Any]:
    raw = ws.recv(timeout=timeout)
    return json.loads(raw if isinstance(raw, str) else raw.decode())


def recv_until(
    ws: ClientConnection, match: Callable[[dict[str, Any]], bool], timeout: float = 3.0
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise AssertionError("expected frame not received")
        message = recv_json(ws, timeout=remaining)
        if match(message):
            return message


def hello_host(edge: EdgeServer, host_id: str, key: Ed25519PrivateKey) -> ClientConnection:
    ws = connect(f"{edge.ws}/v1/host/{host_id}")
    ts = max(int(time.time()), edge.hello_ts + 1)
    edge.hello_ts = ts
    ws.send(
        json.dumps(
            {
                "t": "hello",
                "host_id": host_id,
                "ts": ts,
                "sig": sign(key, f"sevn-v1|edge|{host_id}{ts}".encode()),
            }
        )
    )
    assert recv_json(ws)["t"] == "hello.ok"
    return ws


def open_peer(
    edge: EdgeServer, host_id: str, device_id: str, host: ClientConnection, key: Ed25519PrivateKey
) -> ClientConnection:
    peer = connect(f"{edge.ws}/v1/peer/{host_id}")
    ts = int(time.time())
    peer.send(json.dumps({"t": "hello", "device_id": device_id, "ts": ts, "sig": "x"}))
    hello = recv_until(
        host,
        lambda frame: (
            frame.get("t") == "peer.hello"
            and (frame.get("hello") or {}).get("device_id") == device_id
        ),
    )
    host.send(json.dumps({"t": "peer.accept", "peer": hello["peer"]}))
    return peer


def close_code(ws: ClientConnection) -> int:
    try:
        recv_json(ws, timeout=3.0)
    except ConnectionClosed as exc:
        if exc.rcvd is not None:
            return int(exc.rcvd.code)
        return 1006
    return 1000


def test_host_socket_requires_signed_hello_within_60s_skew(tmp_path: Path) -> None:
    key = Ed25519PrivateKey.generate()
    with running_edge(tmp_path) as edge:
        edge.register_host(HOST_ID, b64u(raw_public(key)))
        now = int(time.time())
        bad = connect(f"{edge.ws}/v1/host/{HOST_ID}")
        bad.send(json.dumps({"t": "hello", "host_id": HOST_ID, "ts": now, "sig": "AAAA"}))
        assert close_code(bad) == 4001
        stale = connect(f"{edge.ws}/v1/host/{HOST_ID}")
        stale_ts = now - 61
        stale.send(
            json.dumps(
                {
                    "t": "hello",
                    "host_id": HOST_ID,
                    "ts": stale_ts,
                    "sig": sign(key, f"sevn-v1|edge|{HOST_ID}{stale_ts}".encode()),
                }
            )
        )
        assert close_code(stale) == 4001
        host = hello_host(edge, HOST_ID, key)
        host.close()


def test_peer_relayed_to_host_and_offer_answer_forwarded(tmp_path: Path) -> None:
    key = Ed25519PrivateKey.generate()
    with running_edge(tmp_path) as edge:
        edge.register_host(HOST_ID, b64u(raw_public(key)))
        host = hello_host(edge, HOST_ID, key)
        peer = open_peer(edge, HOST_ID, "dev_phone", host, key)
        peer.send(json.dumps({"type": "offer", "sdp": "v=0 offer"}))
        relayed = recv_until(host, lambda frame: frame.get("t") == "signal")
        assert relayed["signal"] == {"type": "offer", "sdp": "v=0 offer"}
        host.send(
            json.dumps(
                {"t": "signal", "peer": relayed["peer"], "signal": {"type": "answer", "sdp": "v=0"}}
            )
        )
        assert recv_until(peer, lambda frame: frame.get("type") == "answer")["sdp"] == "v=0"
        host.close()
        peer.close()


def test_turn_endpoint_refuses_unknown_peers_and_sets_attributable_username(
    tmp_path: Path,
) -> None:
    key = Ed25519PrivateKey.generate()
    with running_edge(tmp_path) as edge:
        edge.register_host(HOST_ID, b64u(raw_public(key)))
        host = hello_host(edge, HOST_ID, key)
        peer = open_peer(edge, HOST_ID, "dev_phone", host, key)
        refused = httpx.post(
            f"{edge.http}/v1/turn",
            json={"host_id": HOST_ID, "device_id": "dev_unknown"},
            timeout=3.0,
        )
        assert refused.status_code == 403
        assert refused.json() == {"error": "unknown_peer"}
        granted = httpx.post(
            f"{edge.http}/v1/turn",
            json={"host_id": HOST_ID, "device_id": "dev_phone"},
            timeout=3.0,
        )
        assert granted.status_code == 200
        body = granted.json()
        exp, host_id, who = body["username"].split(":")
        assert host_id == HOST_ID and who == "dev_phone"
        assert abs(int(exp) - (int(time.time()) + 3600)) <= 10
        assert body["ttl"] == 3600
        assert body["urls"] == [
            "turn:turn.example:3478?transport=udp",
            "turn:turn.example:3478?transport=tcp",
        ]
        assert body["credential"]
        # TURN REST is HMAC-SHA1(secret, username).
        import hmac as hmac_mod

        expected = base64.b64encode(
            hmac_mod.new(
                edge.turn_secret.encode(), body["username"].encode(), hashlib.sha1
            ).digest()
        ).decode()
        assert body["credential"] == expected
        host.close()
        peer.close()


def test_hooks_forwarded_raw_and_status_returned(tmp_path: Path) -> None:
    key = Ed25519PrivateKey.generate()
    with running_edge(tmp_path) as edge:
        edge.register_host(HOST_ID, b64u(raw_public(key)))
        host = hello_host(edge, HOST_ID, key)
        raw = b'{"message":"\xc3\xa9"}'
        result: dict[str, Any] = {}

        def post() -> None:
            response = httpx.post(
                f"{edge.http}/v1/hooks/{HOST_ID}/route_1",
                content=raw,
                headers={
                    "X-Sevn-Delivery": "delivery-1",
                    "X-Sevn-Signature": "sha256=" + "a" * 64,
                    "X-Other": "not-forwarded",
                },
                timeout=5.0,
            )
            result["status"] = response.status_code
            result["body"] = response.text

        thread = threading.Thread(target=post)
        thread.start()
        hook = recv_until(host, lambda frame: frame.get("t") == "hook")
        assert hook["route_id"] == "route_1"
        assert hook["headers"] == {
            "X-Sevn-Delivery": "delivery-1",
            "X-Sevn-Signature": "sha256=" + "a" * 64,
        }
        assert unb64u(hook["body"]) == raw
        host.send(
            json.dumps(
                {
                    "t": "hook.response",
                    "id": hook["id"],
                    "status": 202,
                    "body": '{"job_id":"job_1"}',
                    "headers": {"content-type": "application/json"},
                }
            )
        )
        thread.join(timeout=5)
        assert result == {"status": 202, "body": '{"job_id":"job_1"}'}
        host.close()


def test_hooks_body_never_logged(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    key = Ed25519PrivateKey.generate()
    canary = "canary-hook-body-" + "z" * 24
    with running_edge(tmp_path) as edge:
        edge.register_host(HOST_ID, b64u(raw_public(key)))
        host = hello_host(edge, HOST_ID, key)
        assert httpx.get(f"{edge.http}/health", timeout=3.0).status_code == 200
        result: dict[str, Any] = {}

        def post() -> None:
            response = httpx.post(
                f"{edge.http}/v1/hooks/{HOST_ID}/route_1",
                content=json.dumps({"message": canary}).encode(),
                headers={"X-Sevn-Delivery": "delivery-1"},
                timeout=5.0,
            )
            result["status"] = response.status_code

        thread = threading.Thread(target=post)
        thread.start()
        hook = recv_until(host, lambda frame: frame.get("t") == "hook")
        host.send(json.dumps({"t": "hook.response", "id": hook["id"], "status": 202, "body": ""}))
        thread.join(timeout=5)
        captured = capsys.readouterr()
        assert result["status"] == 202
        assert canary not in captured.out and canary not in captured.err
        assert all(canary not in record.getMessage() for record in caplog.records)
        host.close()


def test_push_endpoint_host_only_and_payload_is_an_envelope(tmp_path: Path) -> None:
    key = Ed25519PrivateKey.generate()
    with running_edge(tmp_path) as edge:
        edge.register_host(HOST_ID, b64u(raw_public(key)))
        payload = {
            "device_id": "dev_phone",
            "token": "apns-token",
            "envelope": {
                "v": 1,
                "kid": "dev_phone",
                "ts": 1800000000,
                "exp": 1800003600,
                "n": "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
                "ct": "ciphertext",
            },
        }
        body = json.dumps(payload)
        ts = int(time.time())
        assert httpx.post(f"{edge.http}/v1/push", content=body, timeout=3.0).status_code == 401
        bad = httpx.post(
            f"{edge.http}/v1/push",
            content=body,
            headers={"X-Sevn-Host": HOST_ID, "X-Sevn-Ts": str(ts), "X-Sevn-Sig": "AAAA"},
            timeout=3.0,
        )
        assert bad.status_code == 401
        invalid_body = json.dumps({"envelope": {"v": 2}})
        invalid = httpx.post(
            f"{edge.http}/v1/push",
            content=invalid_body,
            headers={
                "X-Sevn-Host": HOST_ID,
                "X-Sevn-Ts": str(ts),
                "X-Sevn-Sig": sign(
                    key,
                    f"sevn-v1|push|{HOST_ID}{ts}{hashlib.sha256(invalid_body.encode()).hexdigest()}".encode(),
                ),
            },
            timeout=3.0,
        )
        assert invalid.status_code == 400
        ok = httpx.post(
            f"{edge.http}/v1/push",
            content=body,
            headers={
                "X-Sevn-Host": HOST_ID,
                "X-Sevn-Ts": str(ts),
                "X-Sevn-Sig": sign(
                    key,
                    f"sevn-v1|push|{HOST_ID}{ts}{hashlib.sha256(body.encode()).hexdigest()}".encode(),
                ),
            },
            timeout=3.0,
        )
        assert ok.status_code == 202
        assert ok.json() == {"queued": True}


def test_presence_requires_signed_query(tmp_path: Path) -> None:
    key = Ed25519PrivateKey.generate()
    with running_edge(tmp_path) as edge:
        edge.register_host(HOST_ID, b64u(raw_public(key)))
        assert httpx.get(f"{edge.http}/v1/presence/{HOST_ID}", timeout=3.0).status_code == 401
        host = hello_host(edge, HOST_ID, key)
        ts = int(time.time())
        result: dict[str, Any] = {}

        def get() -> None:
            response = httpx.get(
                f"{edge.http}/v1/presence/{HOST_ID}?device=dev_phone&ts={ts}"
                "&nonce=AAAAAAAAAAAAAAAAAAAAAA&sig=c2ln",
                timeout=5.0,
            )
            result["status"] = response.status_code
            result["body"] = response.json()

        thread = threading.Thread(target=get)
        thread.start()
        query = recv_until(host, lambda frame: frame.get("t") == "presence.query")
        assert query["device_id"] == "dev_phone"
        assert query["ts"] == ts and query["sig"] == "c2ln"
        assert query["nonce"] == "AAAAAAAAAAAAAAAAAAAAAA"
        host.send(json.dumps({"t": "presence.result", "id": query["id"], "online": True}))
        thread.join(timeout=5)
        assert result["status"] == 200
        assert result["body"]["online"] is True
        host.close()


def test_kv_equivalent_stores_only_host_to_pubkey(tmp_path: Path) -> None:
    import sqlite3

    key = Ed25519PrivateKey.generate()
    with running_edge(tmp_path) as edge:
        edge.register_host(HOST_ID, b64u(raw_public(key)))
        host = hello_host(edge, HOST_ID, key)
        peer = open_peer(edge, HOST_ID, "dev_phone", host, key)
        peer.send(json.dumps({"type": "offer", "sdp": "v=0"}))
        recv_until(host, lambda frame: frame.get("t") == "signal")
        time.sleep(0.05)
        with sqlite3.connect(edge.db) as connection:
            rows = connection.execute("SELECT host_id, pubkey FROM hosts").fetchall()
        assert rows == [(HOST_ID, b64u(raw_public(key)))]
        host.close()
        peer.close()


def test_host_socket_first_frame_has_auth_timeout(tmp_path: Path) -> None:
    import main as selfhost_main

    key = Ed25519PrivateKey.generate()
    previous = selfhost_main.HOST_AUTH_TIMEOUT_S
    selfhost_main.HOST_AUTH_TIMEOUT_S = 0.2
    try:
        with running_edge(tmp_path) as edge:
            edge.register_host(HOST_ID, b64u(raw_public(key)))
            started = time.monotonic()
            ws = connect(f"{edge.ws}/v1/host/{HOST_ID}")
            assert close_code(ws) == 4001
            assert time.monotonic() - started < 2.0
    finally:
        selfhost_main.HOST_AUTH_TIMEOUT_S = previous


def test_replaced_host_socket_closes_the_old_host(tmp_path: Path) -> None:
    key = Ed25519PrivateKey.generate()
    with running_edge(tmp_path) as edge:
        edge.register_host(HOST_ID, b64u(raw_public(key)))
        old = hello_host(edge, HOST_ID, key)
        replacement = hello_host(edge, HOST_ID, key)
        assert close_code(old) == 1000
        replacement.close()


def test_peer_socket_first_frame_has_auth_timeout(tmp_path: Path) -> None:
    import main as selfhost_main

    key = Ed25519PrivateKey.generate()
    previous = selfhost_main.HOST_AUTH_TIMEOUT_S
    selfhost_main.HOST_AUTH_TIMEOUT_S = 0.2
    try:
        with running_edge(tmp_path) as edge:
            edge.register_host(HOST_ID, b64u(raw_public(key)))
            host = hello_host(edge, HOST_ID, key)
            started = time.monotonic()
            peer = connect(f"{edge.ws}/v1/peer/{HOST_ID}")
            assert close_code(peer) == 4001
            assert time.monotonic() - started < 2.0
            host.close()
    finally:
        selfhost_main.HOST_AUTH_TIMEOUT_S = previous


def test_compose_passes_apns_environment() -> None:
    compose = (ROOT / "edge" / "selfhost" / "compose.yaml").read_text(encoding="utf-8")
    env_example = (ROOT / "edge" / "selfhost" / ".env.example").read_text(encoding="utf-8")
    for name in (
        "APNS_KEY_P8",
        "APNS_KEY_ID",
        "APNS_TEAM_ID",
        "APNS_TOPIC",
        "APNS_BASE_URL",
    ):
        assert f"{name}: ${{{name}:-" in compose
        assert f"{name}=" in env_example
    assert "uvicorn[standard]==0.54.0" in compose
    assert "httpx[http2]==0.28.1" in compose
    assert "--no-proxy-headers" in compose
    assert "--ws-max-size 65536" in compose
    caddy = (ROOT / "edge" / "selfhost" / "Caddyfile").read_text(encoding="utf-8")
    assert "request_body" in caddy and "max_size" in caddy
    assert "header_up X-Forwarded-For {remote_host}" in caddy


def test_replaced_host_with_peer_closes_the_old_peer(tmp_path: Path) -> None:
    key = Ed25519PrivateKey.generate()
    with running_edge(tmp_path) as edge:
        edge.register_host(HOST_ID, b64u(raw_public(key)))
        old = hello_host(edge, HOST_ID, key)
        peer = open_peer(edge, HOST_ID, "dev_phone", old, key)
        replacement = hello_host(edge, HOST_ID, key)
        assert close_code(old) == 1000
        assert close_code(peer) in (1000, 1011, 1006)
        replacement.close()


def test_pending_peer_frames_are_capped_before_host_acceptance(tmp_path: Path) -> None:
    key = Ed25519PrivateKey.generate()
    with running_edge(tmp_path) as edge:
        edge.register_host(HOST_ID, b64u(raw_public(key)))
        host = hello_host(edge, HOST_ID, key)
        peer = connect(f"{edge.ws}/v1/peer/{HOST_ID}")
        peer.send(
            json.dumps(
                {"t": "hello", "device_id": "dev_pending", "ts": int(time.time()), "sig": "x"}
            )
        )
        recv_until(host, lambda frame: frame.get("t") == "peer.hello")
        for index in range(20):
            peer.send(json.dumps({"type": "candidate", "candidate": f"candidate-{index}"}))
        assert close_code(peer) == 4001
        host.close()


def test_public_websocket_frames_are_size_limited(tmp_path: Path) -> None:
    import main as selfhost_main

    key = Ed25519PrivateKey.generate()
    with running_edge(tmp_path) as edge:
        edge.register_host(HOST_ID, b64u(raw_public(key)))
        host = hello_host(edge, HOST_ID, key)
        peer = connect(f"{edge.ws}/v1/peer/{HOST_ID}")
        peer.send("x" * (selfhost_main.MAX_WS_MESSAGE_BYTES + 1))
        assert close_code(peer) == 1009
        with pytest.raises(TimeoutError):
            recv_json(host, timeout=0.2)
        host.close()


def test_public_request_bodies_are_capped(tmp_path: Path) -> None:
    import main as selfhost_main

    with running_edge(tmp_path) as edge:
        assert (
            httpx.post(
                f"{edge.http}/v1/turn",
                content=b"x" * (selfhost_main.MAX_TURN_BODY + 1),
                timeout=5.0,
            ).status_code
            == 413
        )
        assert (
            httpx.post(
                f"{edge.http}/v1/push",
                content=b"x" * (selfhost_main.MAX_PUSH_BODY + 1),
                timeout=5.0,
            ).status_code
            == 413
        )
        assert (
            httpx.post(
                f"{edge.http}/v1/hooks/{HOST_ID}/route_1",
                content=b"x" * (selfhost_main.MAX_HOOK_BODY + 1),
                headers={"X-Sevn-Delivery": "delivery-large"},
                timeout=5.0,
            ).status_code
            == 413
        )


def test_smoke_script_covers_both_edges() -> None:
    smoke = (ROOT / "edge" / "scripts" / "smoke.ts").read_text(encoding="utf-8")
    for marker in ("host", "peer", "turn", "hooks", "push", "presence"):
        assert marker in smoke.lower()
    assert "new WebSocket" in smoke and "wsBase" in smoke


async def test_smoke_passes_against_selfhost(tmp_path: Path) -> None:
    key = Ed25519PrivateKey.generate()
    seed_hex = (
        key.private_bytes(
            serialization.Encoding.Raw,
            serialization.PrivateFormat.Raw,
            serialization.NoEncryption(),
        )
    ).hex()
    with running_edge(tmp_path) as edge:
        edge.register_host(HOST_ID, b64u(raw_public(key)))
        pnpm = shutil.which("pnpm")
        assert pnpm is not None, "pnpm must be on PATH for the edge smoke"
        process = await asyncio.create_subprocess_exec(
            pnpm,
            "--dir",
            str(ROOT / "edge"),
            "exec",
            "tsx",
            "scripts/smoke.ts",
            edge.http,
            "--host-id",
            HOST_ID,
            "--host-seed",
            seed_hex,
            cwd=ROOT,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=60)
        output = stdout.decode()
        assert process.returncode == 0, output + stderr.decode()
        for marker in (
            "host hello ok",
            "peer relay ok",
            "turn ok",
            "hooks ok",
            "presence ok",
            "push ok",
            "smoke ok",
        ):
            assert marker in output, output


def test_apns_dispatch_uses_sealed_envelope_with_fake_endpoint(tmp_path: Path) -> None:
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from cryptography.hazmat.primitives.asymmetric import ec

    requests: list[dict[str, Any]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("content-length", "0"))
            body = self.rfile.read(length).decode()
            requests.append(
                {
                    "path": self.path,
                    "headers": {key.lower(): value for key, value in self.headers.items()},
                    "body": body,
                }
            )
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *_args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    key = ec.generate_private_key(ec.SECP256R1())
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    try:
        with running_edge(
            tmp_path,
            apns={
                "key_p8": pem,
                "key_id": "key123",
                "team_id": "team123",
                "topic": "app.sevn.test",
                "base_url": f"http://127.0.0.1:{server.server_address[1]}",
            },
        ) as edge:
            host_key = Ed25519PrivateKey.generate()
            edge.register_host(HOST_ID, b64u(raw_public(host_key)))
            envelope = {
                "v": 1,
                "kid": "dev_phone",
                "ts": 1800000000,
                "exp": 1800003600,
                "n": b64u(b"n" * 24),
                "ct": b64u(b"c" * 32),
            }
            body = json.dumps(
                {"device_id": "dev_phone", "token": "apns-token-1", "envelope": envelope}
            )
            ts = int(time.time())

            def send_push() -> httpx.Response:
                return httpx.post(
                    f"{edge.http}/v1/push",
                    content=body,
                    headers={
                        "X-Sevn-Host": HOST_ID,
                        "X-Sevn-Ts": str(ts),
                        "X-Sevn-Sig": sign(
                            host_key,
                            f"sevn-v1|push|{HOST_ID}{ts}{hashlib.sha256(body.encode()).hexdigest()}".encode(),
                        ),
                    },
                    timeout=5.0,
                )

            assert send_push().status_code == 202
            deadline = time.monotonic() + 3
            while len(requests) < 1 and time.monotonic() < deadline:
                time.sleep(0.01)
            assert send_push().status_code == 202
            deadline = time.monotonic() + 3
            while len(requests) < 2 and time.monotonic() < deadline:
                time.sleep(0.01)
            assert len(requests) == 2
            assert (
                requests[1]["headers"]["authorization"] == requests[0]["headers"]["authorization"]
            )
            sent = requests[0]
            assert sent["path"] == "/3/device/apns-token-1"
            assert sent["headers"]["apns-topic"] == "app.sevn.test"
            assert sent["headers"]["authorization"].startswith("bearer ")
            payload = json.loads(sent["body"])
            assert payload["aps"] == {
                "alert": {"title": "Sevn", "body": "New message"},
                "mutable-content": 1,
            }
            assert payload["sevn"] == envelope
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_apns_failure_reason_mapping_and_logging(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    import logging
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from cryptography.hazmat.primitives.asymmetric import ec

    requests: list[dict[str, Any]] = []
    reply = {"status": 400, "body": "{}"}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("content-length", "0"))
            self.rfile.read(length)
            requests.append({"path": self.path})
            body = str(reply["body"]).encode()
            self.send_response(int(reply["status"]))
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    key = ec.generate_private_key(ec.SECP256R1())
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    caplog.set_level(logging.INFO, logger="sevn_edge")
    try:
        with running_edge(
            tmp_path,
            apns={
                "key_p8": pem,
                "key_id": "key123",
                "team_id": "team123",
                "topic": "app.sevn.test",
                "base_url": f"http://127.0.0.1:{server.server_address[1]}",
            },
        ) as edge:
            host_key = Ed25519PrivateKey.generate()
            edge.register_host(HOST_ID, b64u(raw_public(host_key)))
            envelope = {
                "v": 1,
                "kid": "dev_phone",
                "ts": 1800000000,
                "exp": 1800003600,
                "n": b64u(b"n" * 24),
                "ct": b64u(b"c" * 32),
            }
            cases = [
                (410, "Unregistered", 410, "Unregistered"),
                (400, "BadDeviceToken", 410, "BadDeviceToken"),
                (400, "DeviceTokenNotForTopic", 502, "DeviceTokenNotForTopic"),
                (400, "BadTopic", 502, "BadTopic"),
                (400, "PayloadTooLarge", 502, "PayloadTooLarge"),
                (404, "BadPath", 502, "BadPath"),
                (400, "FutureAppleReason", 502, None),
                (400, "not-json", 502, None),
                (400, "", 502, None),
                (400, "x" * 9000, 502, None),
            ]
            tokens: list[str] = []
            for index, (apns_status, body, expected, known) in enumerate(cases):
                token = f"apns-token-{index}-secret"
                tokens.append(token)
                payload = json.dumps(
                    {"device_id": "dev_phone", "token": token, "envelope": envelope}
                )
                ts = int(time.time())
                reply["status"] = apns_status
                reply["body"] = (
                    json.dumps({"reason": body})
                    if body not in {"not-json", ""} and not body.startswith("x")
                    else body
                )
                before = len(requests)
                caplog.clear()
                response = httpx.post(
                    f"{edge.http}/v1/push",
                    content=payload,
                    headers={
                        "X-Sevn-Host": HOST_ID,
                        "X-Sevn-Ts": str(ts),
                        "X-Sevn-Sig": sign(
                            host_key,
                            f"sevn-v1|push|{HOST_ID}{ts}{hashlib.sha256(payload.encode()).hexdigest()}".encode(),
                        ),
                    },
                    timeout=5.0,
                )
                assert response.status_code == expected, (apns_status, body)
                deadline = time.monotonic() + 3
                while len(requests) == before and time.monotonic() < deadline:
                    time.sleep(0.01)
                assert len(requests) == before + 1
                logs = "\n".join(record.getMessage() for record in caplog.records)
                assert token not in logs
                if known is not None:
                    assert f'"reason": "{known}"' in logs, (body, logs)
                else:
                    assert "FutureAppleReason" not in logs
            for token in tokens:
                assert all(token not in record.getMessage() for record in caplog.records)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_apns_provider_jwt_is_cached_and_refreshed() -> None:
    from cryptography.hazmat.primitives.asymmetric import ec
    from main import APNS_JWT_REFRESH_S, _apns_jwt

    key = ec.generate_private_key(ec.SECP256R1())
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    config = {
        "key_p8": pem,
        "key_id": "cache-key",
        "team_id": "cache-team",
        "topic": "app.sevn.test",
    }
    issue = 1_900_000_000
    first = _apns_jwt(config, now=issue)
    reused = _apns_jwt(config, now=issue + APNS_JWT_REFRESH_S - 1)
    refreshed = _apns_jwt(config, now=issue + APNS_JWT_REFRESH_S)
    assert reused == first
    assert refreshed != first
    payload = json.loads(unbase64_url(refreshed.split(".")[1]))
    assert payload["iat"] == issue + APNS_JWT_REFRESH_S


def unbase64_url(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


async def test_compose_renders_coturn_external_ip() -> None:
    docker = shutil.which("docker")
    if docker is None:
        pytest.skip("docker is not available for compose config")
    env = {
        **os.environ,
        "SEVN_PUBLIC_IP": "203.0.113.10",
        "TURN_SECRET": "test-turn-secret",
    }
    process = await asyncio.create_subprocess_exec(
        docker,
        "compose",
        "-f",
        str(ROOT / "edge" / "selfhost" / "compose.yaml"),
        "config",
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=60)
    output = stdout.decode()
    assert process.returncode == 0, stderr.decode()
    assert "--external-ip=203.0.113.10" in output


def test_create_app_configures_edge_logging(tmp_path: Path) -> None:
    import logging

    import main as selfhost_main

    logger = logging.getLogger("sevn_edge")
    previous_handlers = list(logger.handlers)
    previous_level = logger.level
    try:
        selfhost_main.create_app(
            db_path=tmp_path / "logging.sqlite",
            turn_secret=secrets.token_urlsafe(16),
        )
        assert logger.level == logging.INFO
        assert logger.handlers
    finally:
        logger.handlers = previous_handlers
        logger.setLevel(previous_level)


def test_captured_host_hello_cannot_replay_to_evict_active_host(tmp_path: Path) -> None:
    key = Ed25519PrivateKey.generate()
    with running_edge(tmp_path) as edge:
        edge.register_host(HOST_ID, b64u(raw_public(key)))
        ts = max(int(time.time()), edge.hello_ts + 1)
        edge.hello_ts = ts
        hello = {
            "t": "hello",
            "host_id": HOST_ID,
            "ts": ts,
            "sig": sign(key, f"sevn-v1|edge|{HOST_ID}{ts}".encode()),
        }
        active = connect(f"{edge.ws}/v1/host/{HOST_ID}")
        active.send(json.dumps(hello))
        assert recv_json(active)["t"] == "hello.ok"
        replay = connect(f"{edge.ws}/v1/host/{HOST_ID}")
        replay.send(json.dumps(hello))
        assert close_code(replay) == 4001
        time.sleep(0.05)
        peer = open_peer(edge, HOST_ID, "dev_phone", active, key)
        active.close()
        peer.close()


def test_pending_peers_are_capped_without_counting_accepted_peers(tmp_path: Path) -> None:
    key = Ed25519PrivateKey.generate()
    with running_edge(tmp_path) as edge:
        edge.register_host(HOST_ID, b64u(raw_public(key)))
        host = hello_host(edge, HOST_ID, key)
        peers: list[ClientConnection] = []
        peer_ids: list[str] = []
        for index in range(8):
            peer = connect(f"{edge.ws}/v1/peer/{HOST_ID}")
            peer.send(
                json.dumps(
                    {
                        "t": "hello",
                        "device_id": f"dev_pending_{index}",
                        "ts": int(time.time()),
                        "sig": "x",
                    }
                )
            )
            hello = recv_until(
                host,
                lambda frame, index=index: (
                    frame.get("t") == "peer.hello"
                    and (frame.get("hello") or {}).get("device_id") == f"dev_pending_{index}"
                ),
            )
            peer_ids.append(str(hello["peer"]))
            peers.append(peer)
        # Accepting one peer frees a pending slot; accepted peers are never counted or dropped.
        host.send(json.dumps({"t": "peer.accept", "peer": peer_ids[0]}))
        recv_until(peers[0], lambda frame: frame.get("t") == "peer.accepted")
        admitted = connect(f"{edge.ws}/v1/peer/{HOST_ID}")
        admitted.send(
            json.dumps(
                {
                    "t": "hello",
                    "device_id": "dev_pending_8",
                    "ts": int(time.time()),
                    "sig": "x",
                }
            )
        )
        recv_until(
            host,
            lambda frame: (
                frame.get("t") == "peer.hello"
                and (frame.get("hello") or {}).get("device_id") == "dev_pending_8"
            ),
        )
        peers.append(admitted)
        extra = connect(f"{edge.ws}/v1/peer/{HOST_ID}")
        extra.send(
            json.dumps(
                {
                    "t": "hello",
                    "device_id": "dev_over_cap",
                    "ts": int(time.time()),
                    "sig": "x",
                }
            )
        )
        assert close_code(extra) == 1011
        for peer in peers:
            peer.close()
        host.close()


def test_hellos_forwarded_to_host_are_rate_limited(tmp_path: Path) -> None:
    key = Ed25519PrivateKey.generate()
    with running_edge(tmp_path) as edge:
        edge.register_host(HOST_ID, b64u(raw_public(key)))
        host = hello_host(edge, HOST_ID, key)
        for index in range(16):
            peer = open_peer(edge, HOST_ID, f"dev_rate_{index}", host, key)
            peer.close()
        limited = connect(f"{edge.ws}/v1/peer/{HOST_ID}")
        limited.send(
            json.dumps(
                {
                    "t": "hello",
                    "device_id": "dev_rate_over",
                    "ts": int(time.time()),
                    "sig": "x",
                }
            )
        )
        assert close_code(limited) == 1011
        host.close()


def test_host_peer_retry_reaches_browser_as_retryable(tmp_path: Path) -> None:
    key = Ed25519PrivateKey.generate()
    with running_edge(tmp_path) as edge:
        edge.register_host(HOST_ID, b64u(raw_public(key)))
        host = hello_host(edge, HOST_ID, key)
        peer = connect(f"{edge.ws}/v1/peer/{HOST_ID}")
        peer.send(
            json.dumps(
                {
                    "t": "hello",
                    "device_id": "dev_retry",
                    "ts": int(time.time()),
                    "sig": "x",
                }
            )
        )
        hello = recv_until(host, lambda frame: frame.get("t") == "peer.hello")
        host.send(json.dumps({"t": "peer.retry", "peer": hello["peer"]}))
        assert recv_until(peer, lambda frame: frame.get("t") == "peer.retry") == {"t": "peer.retry"}
        assert close_code(peer) == 1011
        host.close()


def test_client_address_trusts_only_bundled_caddy_proxy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    import main as selfhost_main

    monkeypatch.delenv("SEVN_EDGE_TRUSTED_PROXY_IPS", raising=False)
    real_getaddrinfo = selfhost_main.socket.getaddrinfo

    def resolve_caddy(host: object, *args: object, **kwargs: object) -> list[tuple[object, ...]]:
        if host == "caddy":
            return [(2, 1, 6, "", ("127.0.0.1", 0))]
        return real_getaddrinfo(host, *args, **kwargs)

    monkeypatch.setattr(selfhost_main.socket, "getaddrinfo", resolve_caddy)
    caddy_peer = SimpleNamespace(
        client=SimpleNamespace(host="127.0.0.1"),
        headers={"x-forwarded-for": "198.51.100.7"},
    )
    assert selfhost_main._client_address(caddy_peer) == "198.51.100.7"
    direct_peer = SimpleNamespace(
        client=SimpleNamespace(host="127.0.0.2"),
        headers={"x-forwarded-for": "198.51.100.7"},
    )
    assert selfhost_main._client_address(direct_peer) == "127.0.0.2"


def test_pending_peer_limit_is_per_client_address(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SEVN_EDGE_TRUSTED_PROXY_IPS", "127.0.0.1")
    key = Ed25519PrivateKey.generate()
    with running_edge(tmp_path) as edge:
        edge.register_host(HOST_ID, b64u(raw_public(key)))
        host = hello_host(edge, HOST_ID, key)
        bad_headers = {"X-Forwarded-For": "198.51.100.10"}
        peers: list[ClientConnection] = []
        for index in range(8):
            peer = connect(f"{edge.ws}/v1/peer/{HOST_ID}", additional_headers=bad_headers)
            peer.send(
                json.dumps(
                    {
                        "t": "hello",
                        "device_id": f"dev_bad_{index}",
                        "ts": int(time.time()),
                        "sig": "x",
                    }
                )
            )
            recv_until(
                host,
                lambda frame, index=index: (
                    frame.get("t") == "peer.hello"
                    and (frame.get("hello") or {}).get("device_id") == f"dev_bad_{index}"
                ),
            )
            peers.append(peer)
        blocked = connect(f"{edge.ws}/v1/peer/{HOST_ID}", additional_headers=bad_headers)
        blocked.send(
            json.dumps(
                {
                    "t": "hello",
                    "device_id": "dev_bad_over",
                    "ts": int(time.time()),
                    "sig": "x",
                }
            )
        )
        assert close_code(blocked) == 1011
        good = connect(
            f"{edge.ws}/v1/peer/{HOST_ID}",
            additional_headers={"X-Forwarded-For": "203.0.113.20"},
        )
        good.send(
            json.dumps(
                {
                    "t": "hello",
                    "device_id": "dev_good",
                    "ts": int(time.time()),
                    "sig": "x",
                }
            )
        )
        hello = recv_until(
            host,
            lambda frame: (
                frame.get("t") == "peer.hello"
                and (frame.get("hello") or {}).get("device_id") == "dev_good"
            ),
        )
        host.send(json.dumps({"t": "peer.accept", "peer": hello["peer"]}))
        recv_until(good, lambda frame: frame.get("t") == "peer.accepted")
        for peer in peers:
            peer.close()
        good.close()
        host.close()


def test_untrusted_forwarded_header_uses_socket_address(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SEVN_EDGE_TRUSTED_PROXY_IPS", "192.0.2.99")
    key = Ed25519PrivateKey.generate()
    with running_edge(tmp_path) as edge:
        edge.register_host(HOST_ID, b64u(raw_public(key)))
        host = hello_host(edge, HOST_ID, key)
        peers: list[ClientConnection] = []
        for index in range(8):
            peer = connect(
                f"{edge.ws}/v1/peer/{HOST_ID}",
                additional_headers={"X-Forwarded-For": f"198.51.100.{index + 1}"},
            )
            peer.send(
                json.dumps(
                    {
                        "t": "hello",
                        "device_id": f"dev_untrusted_{index}",
                        "ts": int(time.time()),
                        "sig": "x",
                    }
                )
            )
            recv_until(
                host,
                lambda frame, index=index: (
                    frame.get("t") == "peer.hello"
                    and (frame.get("hello") or {}).get("device_id") == f"dev_untrusted_{index}"
                ),
            )
            peers.append(peer)
        blocked = connect(
            f"{edge.ws}/v1/peer/{HOST_ID}",
            additional_headers={"X-Forwarded-For": "198.51.100.200"},
        )
        blocked.send(
            json.dumps(
                {
                    "t": "hello",
                    "device_id": "dev_untrusted_over",
                    "ts": int(time.time()),
                    "sig": "x",
                }
            )
        )
        assert close_code(blocked) == 1011
        for peer in peers:
            peer.close()
        host.close()


async def test_hook_and_presence_register_waiter_before_sending(tmp_path: Path) -> None:
    import main as selfhost_main

    class ImmediateHost(selfhost_main.Host):
        async def send(self, frame: dict[str, object]) -> None:
            request_id = str(frame.get("id", ""))
            future = self.pending.get(request_id)
            assert future is not None, "waiter must be registered before the frame is sent"
            if frame.get("t") == "hook":
                future.set_result({"t": "hook.response", "status": 202, "body": "ok"})
            else:
                future.set_result({"t": "presence.result", "online": True})

    app = selfhost_main.create_app(
        db_path=tmp_path / "edge.sqlite", turn_secret=secrets.token_urlsafe(16)
    )
    hub = app.state.hub
    hub.hosts[HOST_ID] = ImmediateHost(host_id=HOST_ID, ws=Any)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://edge"
    ) as client:
        hook = await client.post(f"/v1/hooks/{HOST_ID}/route_1", content=b"{}")
        assert hook.status_code == 202
        assert hook.text == "ok"
        presence = await client.get(
            f"/v1/presence/{HOST_ID}",
            params={
                "device": "dev_phone",
                "ts": str(int(time.time())),
                "nonce": "AAAAAAAAAAAAAAAAAAAAAA",
                "sig": "c2ln",
            },
        )
        assert presence.status_code == 200
        assert presence.json() == {"online": True, "host_id": HOST_ID}


def test_host_peer_close_removes_peer_and_closes_browser(tmp_path: Path) -> None:
    key = Ed25519PrivateKey.generate()
    with running_edge(tmp_path) as edge:
        edge.register_host(HOST_ID, b64u(raw_public(key)))
        host = hello_host(edge, HOST_ID, key)
        peer = connect(f"{edge.ws}/v1/peer/{HOST_ID}")
        peer.send(
            json.dumps(
                {
                    "t": "hello",
                    "device_id": "dev_phone",
                    "ts": int(time.time()),
                    "sig": "x",
                }
            )
        )
        hello = recv_until(host, lambda frame: frame.get("t") == "peer.hello")
        host.send(json.dumps({"t": "peer.accept", "peer": hello["peer"]}))
        recv_until(peer, lambda frame: frame.get("t") == "peer.accepted")
        host.send(
            json.dumps(
                {
                    "t": "peer.close",
                    "peer": hello["peer"],
                    "code": 4003,
                    "reason": "revoked",
                }
            )
        )
        with pytest.raises(ConnectionClosed) as exc:
            recv_json(peer, timeout=3.0)
        assert exc.value.rcvd is not None
        assert exc.value.rcvd.code == 4003
        assert exc.value.rcvd.reason == "revoked"
        refused = httpx.post(
            f"{edge.http}/v1/turn",
            json={"host_id": HOST_ID, "device_id": "dev_phone"},
            timeout=3.0,
        )
        assert refused.status_code == 403
        assert refused.json() == {"error": "unknown_peer"}
        host.close()


async def test_hook_and_presence_send_is_bounded_and_cleans_waiter(tmp_path: Path) -> None:
    import main as selfhost_main

    class StalledWs:
        async def send_text(self, _text: str) -> None:
            await asyncio.Event().wait()

    previous_hook = selfhost_main.HOOK_TIMEOUT_S
    previous_presence = selfhost_main.PRESENCE_TIMEOUT_S
    selfhost_main.HOOK_TIMEOUT_S = 0.15
    selfhost_main.PRESENCE_TIMEOUT_S = 0.15
    try:
        app = selfhost_main.create_app(
            db_path=tmp_path / "edge.sqlite", turn_secret=secrets.token_urlsafe(16)
        )
        host = selfhost_main.Host(host_id=HOST_ID, ws=StalledWs())
        app.state.hub.hosts[HOST_ID] = host
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://edge"
        ) as client:
            started = time.monotonic()
            responses = await asyncio.gather(
                client.post(f"/v1/hooks/{HOST_ID}/route_1", content=b"{}"),
                client.post(f"/v1/hooks/{HOST_ID}/route_1", content=b"{}"),
            )
            assert time.monotonic() - started < 2.0
            for response in responses:
                assert response.status_code == 504
                assert response.json() == {"error": "host_timeout"}
            assert host.pending == {}
            presence = await client.get(
                f"/v1/presence/{HOST_ID}",
                params={
                    "device": "dev_phone",
                    "ts": str(int(time.time())),
                    "nonce": "AAAAAAAAAAAAAAAAAAAAAA",
                    "sig": "c2ln",
                },
            )
            assert presence.status_code == 504
            assert presence.json() == {"error": "host_timeout"}
            assert host.pending == {}
    finally:
        selfhost_main.HOOK_TIMEOUT_S = previous_hook
        selfhost_main.PRESENCE_TIMEOUT_S = previous_presence


async def test_hook_and_presence_pending_waiters_are_bounded(tmp_path: Path) -> None:
    import main as selfhost_main

    app = selfhost_main.create_app(
        db_path=tmp_path / "edge.sqlite", turn_secret=secrets.token_urlsafe(16)
    )
    host = selfhost_main.Host(host_id=HOST_ID, ws=Any)
    loop = asyncio.get_running_loop()
    for index in range(selfhost_main.MAX_PENDING_REQUESTS_PER_HOST):
        host.pending[f"req_{index}"] = loop.create_future()
    app.state.hub.hosts[HOST_ID] = host
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://edge"
    ) as client:
        hook = await client.post(f"/v1/hooks/{HOST_ID}/route_1", content=b"{}")
        assert hook.status_code == 503
        assert hook.json() == {"error": "host_busy"}
        presence = await client.get(
            f"/v1/presence/{HOST_ID}",
            params={
                "device": "dev_phone",
                "ts": str(int(time.time())),
                "nonce": "AAAAAAAAAAAAAAAAAAAAAA",
                "sig": "c2ln",
            },
        )
        assert presence.status_code == 503
        assert presence.json() == {"error": "host_busy"}
    assert len(host.pending) == selfhost_main.MAX_PENDING_REQUESTS_PER_HOST


async def test_oversized_timestamp_digits_are_rejected_without_500(tmp_path: Path) -> None:
    import main as selfhost_main

    app = selfhost_main.create_app(
        db_path=tmp_path / "edge.sqlite", turn_secret=secrets.token_urlsafe(16)
    )
    huge = "9" * 5000
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://edge"
    ) as client:
        turn = await client.post(
            "/v1/turn",
            content=b"{}",
            headers={
                "X-Sevn-Host": HOST_ID,
                "X-Sevn-Ts": huge,
                "X-Sevn-Sig": "AAAA",
            },
        )
        assert turn.status_code == 400
        push = await client.post(
            "/v1/push",
            content=b"{}",
            headers={
                "X-Sevn-Host": HOST_ID,
                "X-Sevn-Ts": huge,
                "X-Sevn-Sig": "AAAA",
            },
        )
        assert push.status_code == 401
        presence = await client.get(
            f"/v1/presence/{HOST_ID}",
            params={
                "device": "dev_phone",
                "ts": huge,
                "nonce": "AAAAAAAAAAAAAAAAAAAAAA",
                "sig": "c2ln",
            },
        )
        assert presence.status_code == 401
        huge_json = b'{"x":' + b"9" * 5000 + b"}"
        turn_json = await client.post(
            "/v1/turn", content=huge_json, headers={"content-type": "application/json"}
        )
        assert turn_json.status_code == 400
        assert turn_json.json() == {"error": "invalid_params"}


def test_huge_json_integer_websocket_frames_do_not_crash_edges(tmp_path: Path) -> None:
    key = Ed25519PrivateKey.generate()
    huge_frame = '{"t":"hello","x":' + "9" * 5000 + "}"
    with running_edge(tmp_path) as edge:
        edge.register_host(HOST_ID, b64u(raw_public(key)))
        unauthenticated = connect(f"{edge.ws}/v1/host/{HOST_ID}")
        unauthenticated.send(huge_frame)
        assert close_code(unauthenticated) == 4001
        host = hello_host(edge, HOST_ID, key)
        host.send(huge_frame)
        peer = connect(f"{edge.ws}/v1/peer/{HOST_ID}")
        peer.send('{"t":"hello","device_id":"dev_phone","ts":1,"sig":"x","x":' + "9" * 5000 + "}")
        assert close_code(peer) == 4001
        # The authenticated host loop stays alive after the malformed frame.
        healthy = connect(f"{edge.ws}/v1/peer/{HOST_ID}")
        healthy.send(
            json.dumps(
                {"t": "hello", "device_id": "dev_healthy", "ts": int(time.time()), "sig": "x"}
            )
        )
        hello = recv_until(
            host,
            lambda frame: (
                frame.get("t") == "peer.hello"
                and (frame.get("hello") or {}).get("device_id") == "dev_healthy"
            ),
        )
        host.send(json.dumps({"t": "peer.accept", "peer": hello["peer"]}))
        healthy.close()
        host.close()


def test_pair_hello_is_relayed_and_closes_without_becoming_a_peer(tmp_path: Path) -> None:
    key = Ed25519PrivateKey.generate()
    with running_edge(tmp_path) as edge:
        edge.register_host(HOST_ID, b64u(raw_public(key)))
        host = hello_host(edge, HOST_ID, key)
        peer = connect(f"{edge.ws}/v1/peer/{HOST_ID}")
        peer.send(
            json.dumps(
                {
                    "t": "pair.hello",
                    "pair_id": "ux4mEqFBmLIJOYc5B31aKw",
                    "nonce": "bg",
                    "ct": "Y3Q",
                }
            )
        )
        request = recv_until(host, lambda frame: frame.get("t") == "pair.hello")
        assert request["hello"]["pair_id"] == "ux4mEqFBmLIJOYc5B31aKw"
        host.send(
            json.dumps(
                {
                    "t": "pair.paired",
                    "peer": request["peer"],
                    "ct": "c2VhbGVk",
                    "sig": "c2ln",
                }
            )
        )
        reply = recv_json(peer)
        assert reply == {"t": "pair.paired", "ct": "c2VhbGVk", "sig": "c2ln"}
        delivered = recv_until(
            host,
            lambda frame: (
                frame.get("t") == "pair.delivered" and frame.get("peer") == request["peer"]
            ),
        )
        assert delivered == {"t": "pair.delivered", "peer": request["peer"]}
        with pytest.raises(ConnectionClosed) as exc:
            recv_json(peer, timeout=2.0)
        assert exc.value.rcvd is not None
        assert exc.value.rcvd.code == 1000
        assert exc.value.rcvd.reason == "paired"
        refused = httpx.post(
            f"{edge.http}/v1/turn",
            json={"host_id": HOST_ID, "device_id": "dev_phone"},
            timeout=3.0,
        )
        assert refused.status_code == 403
        host.close()


def test_pair_hello_refusal_is_uniform(tmp_path: Path) -> None:
    key = Ed25519PrivateKey.generate()
    with running_edge(tmp_path) as edge:
        edge.register_host(HOST_ID, b64u(raw_public(key)))
        host = hello_host(edge, HOST_ID, key)
        peer = connect(f"{edge.ws}/v1/peer/{HOST_ID}")
        peer.send(json.dumps({"t": "pair.hello", "pair_id": "unknown", "nonce": "bg", "ct": "Y3Q"}))
        request = recv_until(host, lambda frame: frame.get("t") == "pair.hello")
        host.send(json.dumps({"t": "pair.reject", "peer": request["peer"]}))
        assert recv_json(peer) == {"t": "pair.reject"}
        with pytest.raises(ConnectionClosed) as exc:
            recv_json(peer, timeout=2.0)
        assert exc.value.rcvd is not None
        assert exc.value.rcvd.code == 4001
        assert exc.value.rcvd.reason == "unauthorized"
        host.close()


def test_pair_hello_disconnect_and_timeout_cancel_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import main

    monkeypatch.setattr(main, "PEER_ACCEPT_TIMEOUT_S", 0.15)
    key = Ed25519PrivateKey.generate()
    with running_edge(tmp_path) as edge:
        edge.register_host(HOST_ID, b64u(raw_public(key)))
        host = hello_host(edge, HOST_ID, key)
        peer = connect(f"{edge.ws}/v1/peer/{HOST_ID}")
        peer.send(
            json.dumps(
                {
                    "t": "pair.hello",
                    "pair_id": "disconnect_pair",
                    "nonce": "bg",
                    "ct": "Y3Q",
                }
            )
        )
        request = recv_until(host, lambda frame: frame.get("t") == "pair.hello")
        peer.close()
        cancel = recv_until(
            host,
            lambda frame: frame.get("t") == "pair.cancel" and frame.get("peer") == request["peer"],
        )
        assert cancel == {"t": "pair.cancel", "peer": request["peer"]}
        # A late sealed response after the pending pair disappeared also cancels.
        host.send(
            json.dumps(
                {
                    "t": "pair.paired",
                    "peer": request["peer"],
                    "ct": "c2VhbGVk",
                    "sig": "c2ln",
                }
            )
        )
        late = recv_until(
            host,
            lambda frame: frame.get("t") == "pair.cancel" and frame.get("peer") == request["peer"],
        )
        assert late == {"t": "pair.cancel", "peer": request["peer"]}
        # An unanswered pair expires at the accept deadline and cancels the host.
        expiring = connect(f"{edge.ws}/v1/peer/{HOST_ID}")
        expiring.send(
            json.dumps(
                {
                    "t": "pair.hello",
                    "pair_id": "expiring_pair",
                    "nonce": "bg",
                    "ct": "Y3Q",
                }
            )
        )
        expiring_request = recv_until(host, lambda frame: frame.get("t") == "pair.hello")
        rejected = recv_json(expiring, timeout=2.0)
        assert rejected == {"t": "pair.reject"}
        expired_cancel = recv_until(
            host,
            lambda frame: (
                frame.get("t") == "pair.cancel" and frame.get("peer") == expiring_request["peer"]
            ),
        )
        assert expired_cancel == {"t": "pair.cancel", "peer": expiring_request["peer"]}
        host.close()


def test_live_activity_push_validation_and_dispatch(tmp_path: Path) -> None:
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from cryptography.hazmat.primitives.asymmetric import ec
    from main import parse_activity_push

    requests: list[dict[str, Any]] = []
    apns_status = [200]

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("content-length", "0"))
            body = self.rfile.read(length).decode()
            requests.append(
                {
                    "path": self.path,
                    "headers": {key.lower(): value for key, value in self.headers.items()},
                    "body": body,
                }
            )
            self.send_response(apns_status[0])
            self.send_header("content-type", "application/json")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *_args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    key = ec.generate_private_key(ec.SECP256R1())
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    try:
        envelope = {
            "v": 1,
            "kid": "dev_phone",
            "ts": 1800000000,
            "exp": 1800003600,
            "n": b64u(b"n" * 24),
            "ct": b64u(b"c" * 32),
        }
        good = {
            "kind": "activity",
            "device_id": "dev_phone",
            "token": "activity-token-1",
            "activity": {
                "event": "end",
                "priority": 10,
                "timestamp": 1800000000,
                "stale_date": 1800000900,
                "content_state": {
                    "running_count": 0,
                    "bot_name": "Builder",
                    "status": "idle",
                },
            },
            "envelope": envelope,
        }
        assert parse_activity_push(good) is not None
        assert parse_activity_push({**good, "kind": "notification"}) is None
        assert (
            parse_activity_push(
                {
                    **good,
                    "activity": {
                        **good["activity"],
                        "content_state": {"running_count": 1, "text": "secret"},
                    },
                }
            )
            is None
        )
        assert (
            parse_activity_push(
                {
                    **good,
                    "activity": {**good["activity"], "event": "start"},
                }
            )
            is None
        )
        with running_edge(
            tmp_path,
            apns={
                "key_p8": pem,
                "key_id": "key123",
                "team_id": "team123",
                "topic": "bot.sevn.app",
                "base_url": f"http://127.0.0.1:{server.server_address[1]}",
            },
        ) as edge:
            host_key = Ed25519PrivateKey.generate()
            edge.register_host(HOST_ID, b64u(raw_public(host_key)))
            body = json.dumps(good)
            ts = int(time.time())
            response = httpx.post(
                f"{edge.http}/v1/push",
                content=body,
                headers={
                    "X-Sevn-Host": HOST_ID,
                    "X-Sevn-Ts": str(ts),
                    "X-Sevn-Sig": sign(
                        host_key,
                        f"sevn-v1|push|{HOST_ID}{ts}{hashlib.sha256(body.encode()).hexdigest()}".encode(),
                    ),
                },
                timeout=5.0,
            )
            assert response.status_code == 202
            deadline = time.monotonic() + 3
            while len(requests) < 1 and time.monotonic() < deadline:
                time.sleep(0.01)
            assert len(requests) == 1
            sent = requests[0]
            assert sent["path"] == "/3/device/activity-token-1"
            assert sent["headers"]["apns-push-type"] == "liveactivity"
            assert sent["headers"]["apns-topic"] == "bot.sevn.app.push-type.liveactivity"
            assert sent["headers"]["apns-priority"] == "10"
            payload = json.loads(sent["body"])
            assert payload["aps"] == {
                "timestamp": 1800000000,
                "event": "end",
                "content-state": {
                    "running_count": 0,
                    "bot_name": "Builder",
                    "status": "idle",
                },
                "stale-date": 1800000900,
            }
            assert payload["sevn"] == envelope

            # Invalid APNs tokens preserve their status so the host can retire them;
            # transient APNs failures stay 502 for host retry.
            apns_status[0] = 410
            dead = httpx.post(
                f"{edge.http}/v1/push",
                content=body,
                headers={
                    "X-Sevn-Host": HOST_ID,
                    "X-Sevn-Ts": str(ts),
                    "X-Sevn-Sig": sign(
                        host_key,
                        f"sevn-v1|push|{HOST_ID}{ts}{hashlib.sha256(body.encode()).hexdigest()}".encode(),
                    ),
                },
                timeout=5.0,
            )
            assert dead.status_code == 410
            apns_status[0] = 500
            transient = httpx.post(
                f"{edge.http}/v1/push",
                content=body,
                headers={
                    "X-Sevn-Host": HOST_ID,
                    "X-Sevn-Ts": str(ts),
                    "X-Sevn-Sig": sign(
                        host_key,
                        f"sevn-v1|push|{HOST_ID}{ts}{hashlib.sha256(body.encode()).hexdigest()}".encode(),
                    ),
                },
                timeout=5.0,
            )
            assert transient.status_code == 502
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
