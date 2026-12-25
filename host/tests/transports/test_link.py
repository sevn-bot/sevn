"""sevn-link supervisor and local WebRTC signalling (plan 0065 W1.1, W1.2)."""

from __future__ import annotations

import json
import os
import stat
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from support.http_app import running_app

_FAKE_LINK = """#!{python}
import json, os, signal, socket, struct, sys, time

def log(entry):
    path = os.environ.get("FAKE_LINK_LOG")
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry) + "\\n")

log({{"event": "start", "pid": os.getpid(), "argv": sys.argv[1:]}})
message = os.environ.get("FAKE_LINK_MESSAGE", "fake link started")
print(json.dumps({{"level": "INFO", "message": message}}), file=sys.stderr, flush=True)
if os.environ.get("FAKE_LINK_IGNORE_SIGTERM") == "1":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
if os.environ.get("FAKE_LINK_EXIT_IMMEDIATELY") == "1":
    sys.exit(1)

args = sys.argv[1:]
sock_path = args[args.index("--sock") + 1] if "--sock" in args else ""
sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
for _ in range(300):
    try:
        sock.connect(sock_path)
        break
    except OSError:
        time.sleep(0.02)
else:
    sys.exit(2)

def recv_exact(n):
    data = b""
    while len(data) < n:
        chunk = sock.recv(n - len(data))
        if not chunk:
            return None
        data += chunk
    return data

def read_frame():
    head = recv_exact(4)
    if head is None:
        return None
    size = struct.unpack("!I", head)[0]
    body = recv_exact(size)
    if body is None:
        return None
    return body[0], json.loads(body[1:].decode("utf-8"))

def send_frame(kind, payload):
    body = bytes([kind]) + json.dumps(payload).encode("utf-8")
    sock.sendall(struct.pack("!I", len(body)) + body)

hello_version = int(os.environ.get("FAKE_LINK_HELLO_VERSION", "1"))
send_frame(0x7F, {{"version": hello_version}})
while True:
    frame = read_frame()
    if frame is None:
        break
    kind, payload = frame
    log({{"event": "frame", "kind": kind, "payload": payload}})
    if kind == 0x7F:
        continue
    if kind == 0x10:
        signal = payload.get("json", {{}})
        if signal.get("kind") == "offer":
            conn_id = payload["conn_id"]
            answer = {{"kind": "answer", "sdp": "v=0 fake answer", "candidates": []}}
            send_frame(0x10, {{"conn_id": conn_id, "json": answer}})
            send_frame(0x01, {{"conn_id": conn_id, "transport": "webrtc"}})
            if os.environ.get("FAKE_LINK_METRICS") == "1":
                metrics = [
                    {{
                        "conn_id": conn_id,
                        "rtt_ms": 3.0,
                        "bytes_sent": 1,
                        "bytes_received": 2,
                        "candidate_type": "host",
                    }}
                ]
                send_frame(0x20, {{"json": {{"connections": metrics}}}})
            if os.environ.get("FAKE_LINK_MODE") == "protocol":
                params = {{"note": "hi", "op_id": "op-link-ping"}}
                req = {{"t": "req", "id": "r1", "m": "system.ping", "p": params}}
                send_frame(0x02, {{"conn_id": conn_id, "text": json.dumps(req)}})
sock.close()
"""


@pytest.fixture
def home() -> Any:
    from support.serve import short_root

    with short_root() as root:
        yield root


def _fake_link(tmp_path: Path) -> Path:
    script = tmp_path / "fake-link"
    script.write_text(_FAKE_LINK.format(python=sys.executable), encoding="utf-8")
    script.chmod(0o755)
    return script


def _write_config(tmp_path: Path, binary: Path, *, term_timeout: float = 0.3) -> None:
    tmp_path.mkdir(parents=True, exist_ok=True)
    (tmp_path / "config.toml").write_text(
        '[secrets]\nbackend = "age-file"\n\n'
        '[http]\nhost = "127.0.0.1"\nport = 8787\n\n'
        "[link]\n"
        "enabled = true\n"
        f'binary = "{binary}"\n'
        f"term_timeout = {term_timeout}\n",
        encoding="utf-8",
    )


def _log_lines(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            rows.append(json.loads(line))
    return rows


def _wait_until(predicate: Any, timeout: float = 8.0) -> Any:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError("condition not met in time")


_HELLO = {
    "t": "hello",
    "proto": [1, 1],
    "client": "web",
    "device": "dev_test",
    "last_seq": 0,
    "caps": [],
}


def _login_and_socket(client: Any, token: str) -> Any:
    socket = client.websocket_connect("/ws")
    socket.__enter__()
    socket.send_json(_HELLO)
    socket.send_json({"t": "auth", "token": token})
    welcome = socket.receive_json()
    assert welcome["t"] == "welcome"
    return socket


def _recv_res(socket: Any, req_id: str) -> dict[str, Any]:
    for _ in range(20):
        frame = socket.receive_json()
        if frame.get("t") == "res" and frame.get("id") == req_id:
            return frame
    raise AssertionError("no matching res frame")


def test_supervisor_starts_and_restarts_link(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    binary = _fake_link(home)
    log = home / "fake.log"
    monkeypatch.setenv("FAKE_LINK_LOG", str(log))
    monkeypatch.setenv("FAKE_LINK_EXIT_IMMEDIATELY", "1")
    _write_config(home, binary)
    with running_app(home, monkeypatch):
        starts = _wait_until(
            lambda: (
                [row for row in _log_lines(log) if row.get("event") == "start"]
                if len([row for row in _log_lines(log) if row.get("event") == "start"]) >= 2
                else None
            )
        )
        assert len(starts) >= 2


def test_socket_mode_0600(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    binary = _fake_link(home)
    log = home / "fake.log"
    monkeypatch.setenv("FAKE_LINK_LOG", str(log))
    _write_config(home, binary)
    with running_app(home, monkeypatch):
        sock = home / "run" / "link.sock"
        _wait_until(lambda: sock.exists())
        mode = stat.S_IMODE(sock.stat().st_mode)
        assert mode == 0o600
        _wait_until(lambda: _log_lines(log))


def test_stderr_json_ingested_with_component(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from sevn.log import logger

    binary = _fake_link(home)
    log = home / "fake.log"
    monkeypatch.setenv("FAKE_LINK_LOG", str(log))
    _write_config(home, binary)
    captured: list[str] = []
    sink_id = logger.add(
        lambda message: captured.append(str(message)),
        format="{extra[component]}|{message}",
        filter=lambda record: record["extra"].get("component") == "link",
    )
    try:
        with running_app(home, monkeypatch):
            _wait_until(lambda: any("link|fake link started" in line for line in captured))
    finally:
        logger.remove(sink_id)
    assert any("link|fake link started" in line for line in captured)


def test_shutdown_sigterm_then_kill(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    binary = _fake_link(home)
    log = home / "fake.log"
    monkeypatch.setenv("FAKE_LINK_LOG", str(log))
    monkeypatch.setenv("FAKE_LINK_IGNORE_SIGTERM", "1")
    _write_config(home, binary, term_timeout=0.2)
    started = time.monotonic()
    with running_app(home, monkeypatch):
        entry = _wait_until(lambda: _log_lines(log) or None)[0]
        assert entry["event"] == "start"
        pid = int(entry["pid"])
    elapsed = time.monotonic() - started
    assert elapsed < 4.0
    deadline = time.monotonic() + 2.0
    alive = True
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            alive = False
            break
        time.sleep(0.05)
    assert not alive, f"fake link {pid} survived shutdown"


async def test_link_signalling_methods_require_session(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.api import link as link_api
    from sevn.protocol.registry import dispatch
    from sevn.protocol.session import Session

    _write_config(home, _fake_link(home))
    assert link_api.link_offer is not None
    session = Session.for_test(scope="read_only")
    for method, params in (
        ("link.offer", {"sdp": "v=0"}),
        ("link.candidate", {"candidate": "candidate:1 1 udp 1 127.0.0.1 1 typ host"}),
        ("link.close", {}),
    ):
        outcome = await dispatch(
            session,
            _parse_req({"id": "1", "t": "req", "m": method, "p": params}),
        )
        assert outcome.e is not None
        assert outcome.e.code == "forbidden"
    with running_app(home, monkeypatch) as (_app, _token, client):
        typed_client: Any = client
        with typed_client.websocket_connect("/ws") as socket:
            socket.send_json(_HELLO)
            socket.send_json({"t": "req", "id": "early", "m": "link.offer", "p": {"sdp": "v=0"}})
            frame = socket.receive_json()
            assert frame["t"] == "res"
            assert frame["e"]["code"] == "protocol_error"


def _parse_req(data: dict[str, Any]) -> Any:
    from sevn.contracts.frames import parse

    return parse(json.dumps(data))


def test_webrtc_session_inherits_ws_identity(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    binary = _fake_link(home)
    log = home / "fake.log"
    monkeypatch.setenv("FAKE_LINK_LOG", str(log))
    _write_config(home, binary)
    with running_app(home, monkeypatch) as (_app, token, client):
        from sevn.transports import link as link_transport

        socket = _login_and_socket(client, token)
        try:
            socket.send_json(
                {"t": "req", "id": "offer-1", "m": "link.offer", "p": {"sdp": "v=0 offer"}}
            )
            frame = _recv_res(socket, "offer-1")
            assert frame.get("r", {}).get("answer_sdp") == "v=0 fake answer"
            supervisor = _wait_until(link_transport.active)
            sessions = _wait_until(lambda: list(supervisor.sessions.values()) or None)
            assert len(sessions) == 1
            session = sessions[0]
            assert session.scope == "owner"
            assert session.loopback is True
        finally:
            socket.__exit__(None, None, None)


def test_protocol_works_over_link(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    binary = _fake_link(home)
    log = home / "fake.log"
    monkeypatch.setenv("FAKE_LINK_LOG", str(log))
    monkeypatch.setenv("FAKE_LINK_MODE", "protocol")
    _write_config(home, binary)
    with running_app(home, monkeypatch) as (_app, token, client):
        socket = _login_and_socket(client, token)
        try:
            socket.send_json(
                {"t": "req", "id": "offer-1", "m": "link.offer", "p": {"sdp": "v=0 offer"}}
            )
            resource = _recv_res(socket, "offer-1")
            assert "answer_sdp" in resource.get("r", {})

            def received_text_frames() -> list[dict[str, Any]]:
                out: list[dict[str, Any]] = []
                for row in _log_lines(log):
                    if row.get("event") != "frame" or row.get("kind") != 0x02:
                        continue
                    try:
                        out.append(json.loads(row["payload"]["text"]))
                    except (KeyError, json.JSONDecodeError):
                        continue
                return out

            frames = _wait_until(
                lambda: (
                    received_text_frames()
                    if any(
                        frame.get("t") == "evt" and frame.get("k") == "system.ping"
                        for frame in received_text_frames()
                    )
                    else None
                )
            )
            res = next(frame for frame in frames if frame.get("t") == "res")
            assert res["r"]["seq"] >= 1
            evt = next(
                frame
                for frame in frames
                if frame.get("t") == "evt" and frame.get("k") == "system.ping"
            )
            assert evt["s"] == res["r"]["seq"]
        finally:
            socket.__exit__(None, None, None)


def test_link_stderr_log_redacts_registered_secret(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.log import logger
    from support.canary import canary

    binary = _fake_link(home)
    log = home / "fake.log"
    monkeypatch.setenv("FAKE_LINK_LOG", str(log))
    _write_config(home, binary)
    monkeypatch.setenv("SEVN_HOME", str(home))
    monkeypatch.setenv("SEVN_SECRETS__BACKEND", "age-file")
    with canary() as probe:
        monkeypatch.setenv("FAKE_LINK_MESSAGE", f"link started with {probe.value}")
        captured: list[str] = []
        sink_id = logger.add(
            lambda message: captured.append(str(message)),
            format="{message}",
            filter=lambda record: record["extra"].get("component") == "link",
        )
        try:
            with running_app(home, monkeypatch):
                _wait_until(lambda: any("link started with" in line for line in captured))
        finally:
            logger.remove(sink_id)
        assert any("link started with" in line for line in captured)
        assert all(probe.value not in line for line in captured)


async def test_closing_one_ws_session_keeps_the_other_link(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    from support.serve import make_home, serve
    from websockets.asyncio.client import connect

    root = home / "serve"
    root.mkdir(parents=True, exist_ok=True)
    binary = _fake_link(home)
    log = home / "fake.log"
    monkeypatch.setenv("FAKE_LINK_LOG", str(log))
    monkeypatch.setenv("FAKE_LINK_METRICS", "1")
    serve_home = make_home(root)
    (serve_home / "config.toml").write_text(
        '[secrets]\nbackend = "age-file"\n\n'
        '[http]\nhost = "127.0.0.1"\n\n'
        f'[link]\nenabled = true\nbinary = "{binary}"\n',
        encoding="utf-8",
    )
    with serve(serve_home) as served:

        async def open_session() -> Any:
            ws = await connect(served.url)
            await ws.send(json.dumps(_HELLO))
            await ws.send(json.dumps({"t": "auth", "token": token}))
            while True:
                frame = json.loads(await asyncio.wait_for(ws.recv(), 5))
                if frame.get("t") == "welcome":
                    return ws

        async def request(ws: Any, req_id: str, method: str, params: dict[str, Any]) -> Any:
            await ws.send(json.dumps({"t": "req", "id": req_id, "m": method, "p": params}))
            while True:
                frame = json.loads(await asyncio.wait_for(ws.recv(), 5))
                if frame.get("t") == "res" and frame.get("id") == req_id:
                    return frame

        token = (serve_home / "run" / "token").read_text(encoding="utf-8").strip()
        first = await open_session()
        second = await open_session()
        try:
            frame = await request(first, "offer-1", "link.offer", {"sdp": "v=0 one"})
            assert frame["r"]["answer_sdp"] == "v=0 fake answer"
            frame = await request(second, "offer-2", "link.offer", {"sdp": "v=0 two"})
            assert frame["r"]["answer_sdp"] == "v=0 fake answer"
            offers = [
                row["payload"]["conn_id"]
                for row in _log_lines(log)
                if row.get("event") == "frame"
                and row.get("kind") == 0x10
                and row["payload"].get("json", {}).get("kind") == "offer"
            ]
            assert len(offers) == 2

            async def link_stats() -> list[dict[str, Any]]:
                frame = await request(second, "info", "system.info", {})
                return list(frame["r"]["caps"]["link_stats"] or [])

            deadline = time.monotonic() + 8
            stats: list[dict[str, Any]] = []
            while time.monotonic() < deadline:
                stats = await link_stats()
                if len(stats) == 2:
                    break
                await asyncio.sleep(0.05)
            assert {item["conn_id"] for item in stats} == set(offers)

            await first.close()
            deadline = time.monotonic() + 8
            closes: list[dict[str, Any]] = []
            while time.monotonic() < deadline:
                closes = [
                    row
                    for row in _log_lines(log)
                    if row.get("event") == "frame" and row.get("kind") == 0x04
                ]
                if closes:
                    break
                await asyncio.sleep(0.05)
            assert [row["payload"]["conn_id"] for row in closes] == [offers[0]]
            deadline = time.monotonic() + 8
            stats = []
            while time.monotonic() < deadline:
                stats = await link_stats()
                if [item["conn_id"] for item in stats] == [offers[1]]:
                    break
                await asyncio.sleep(0.05)
            assert [item["conn_id"] for item in stats] == [offers[1]]
            frame = await request(
                second,
                "ping",
                "system.ping",
                {"note": "still here", "op_id": "op-still"},
            )
            assert frame["r"]["seq"] >= 1
        finally:
            await second.close()


def test_bad_sidecar_hello_is_not_ready(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    binary = _fake_link(home)
    log = home / "fake.log"
    monkeypatch.setenv("FAKE_LINK_LOG", str(log))
    monkeypatch.setenv("FAKE_LINK_HELLO_VERSION", "2")
    _write_config(home, binary)
    with running_app(home, monkeypatch):
        from sevn.transports import link as link_transport

        # The sidecar exits only when the host drops it, so a second start proves the
        # first one was rejected.
        _wait_until(
            lambda: len([row for row in _log_lines(log) if row.get("event") == "start"]) >= 2
        )
        supervisor = link_transport.active()
        assert supervisor is not None
        assert not supervisor.ready
        assert supervisor.sessions == {}


def test_metrics_cleared_when_sidecar_disconnects(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    binary = _fake_link(home)
    log = home / "fake.log"
    monkeypatch.setenv("FAKE_LINK_LOG", str(log))
    monkeypatch.setenv("FAKE_LINK_METRICS", "1")
    _write_config(home, binary)
    with running_app(home, monkeypatch) as (_app, token, client):
        socket = _login_and_socket(client, token)
        try:
            socket.send_json(
                {"t": "req", "id": "offer-1", "m": "link.offer", "p": {"sdp": "v=0 offer"}}
            )
            assert "answer_sdp" in _recv_res(socket, "offer-1")["r"]

            def fetch_stats() -> list[dict[str, Any]]:
                socket.send_json({"t": "req", "id": "info", "m": "system.info", "p": {}})
                frame = _recv_res(socket, "info")
                return list(frame["r"]["caps"]["link_stats"] or [])

            _wait_until(lambda: fetch_stats() or None)
            entry = next(row for row in _log_lines(log) if row.get("event") == "start")
            os.kill(int(entry["pid"]), 9)
            _wait_until(lambda: fetch_stats() == [] or None)
            assert fetch_stats() == []
        finally:
            socket.__exit__(None, None, None)


async def test_reused_session_id_still_closes_its_link(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    from sevn.config import Settings
    from sevn.paths import Paths
    from sevn.protocol.session import Session
    from sevn.transports.link import KIND_CONN_CLOSE, LinkSupervisor, LinkUnavailable

    frames: list[int] = []
    sent = asyncio.Event()

    async def record(self: LinkSupervisor, kind: int, payload: dict[str, object]) -> None:
        frames.append(kind)
        sent.set()

    monkeypatch.setenv("SEVN_HOME", str(home))
    monkeypatch.setattr(LinkSupervisor, "ready", property(lambda self: True))
    monkeypatch.setattr(LinkSupervisor, "_send_frame", record)
    hub: Any = None
    supervisor: Any = LinkSupervisor(paths=Paths.from_env(), hub=hub, settings=Settings())
    session: Any = Session.for_test(scope="owner")
    session._device_caps = None
    # An earlier session closed, and Python gave its id() to this one.
    await supervisor._close_session_conns(id(session))

    offer = asyncio.create_task(supervisor.offer(session, "v=0 offer"))
    await asyncio.wait_for(sent.wait(), timeout=5)
    for hook in list(session._close_hooks):
        await hook()
    offer.cancel()
    with pytest.raises((LinkUnavailable, asyncio.CancelledError)):
        await offer
    assert frames[-1] == KIND_CONN_CLOSE


async def test_screen_attach_round_trips_capture_start_result(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.config import Settings
    from sevn.paths import Paths
    from sevn.protocol.session import Session
    from sevn.transports.link import KIND_SIGNAL, LinkSupervisor, ScreenAttachError

    sent: list[dict[str, object]] = []
    outcomes: list[dict[str, object]] = []

    async def record(self: LinkSupervisor, kind: int, payload: dict[str, object]) -> None:
        assert kind == KIND_SIGNAL
        signal = payload["json"]
        assert isinstance(signal, dict)
        body = dict(signal)
        sent.append(body)
        if body.get("attach") is True:
            request_id = body["request_id"]
            assert isinstance(request_id, str)
            await self._dispatch(
                KIND_SIGNAL,
                {
                    "conn_id": payload["conn_id"],
                    "json": {
                        "kind": "screen",
                        "request_id": request_id,
                        **outcomes.pop(0),
                    },
                },
            )

    monkeypatch.setenv("SEVN_HOME", str(home))
    monkeypatch.setattr(LinkSupervisor, "ready", property(lambda self: True))
    monkeypatch.setattr(LinkSupervisor, "_send_frame", record)
    hub: Any = None
    supervisor: Any = LinkSupervisor(paths=Paths.from_env(), hub=hub, settings=Settings())
    session: Any = Session.for_test(scope="owner")
    supervisor._session_conn[id(session)] = "conn-screen"

    outcomes.append({"ok": True})
    await supervisor.screen_attach(session, True)
    assert sent[-1]["kind"] == "screen" and sent[-1]["attach"] is True
    assert isinstance(sent[-1]["request_id"], str)
    assert supervisor._screen_requests == {}

    outcomes.append(
        {
            "ok": False,
            "error": {
                "code": "needs_permission",
                "message": "Screen Recording permission is needed to view this Mac",
            },
        }
    )
    with pytest.raises(ScreenAttachError) as caught:
        await supervisor.screen_attach(session, True)
    assert caught.value.code == "needs_permission"
    assert caught.value.message == "Screen Recording permission is needed to view this Mac"
    assert supervisor._screen_requests == {}

    await supervisor.screen_attach(session, False)
    assert sent[-1] == {"kind": "screen", "attach": False}


async def test_link_is_not_ready_before_the_sidecar_hello(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.config import Settings
    from sevn.paths import Paths
    from sevn.transports.link import LinkSupervisor

    class OpenWriter:
        def is_closing(self) -> bool:
            return False

    monkeypatch.setenv("SEVN_HOME", str(home))
    hub: Any = None
    supervisor: Any = LinkSupervisor(paths=Paths.from_env(), hub=hub, settings=Settings())
    supervisor._writer = OpenWriter()
    assert not supervisor.ready
    supervisor._ready_event.set()
    assert supervisor.ready


def test_link_binary_resolves_from_sevn_runtimes_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.config import Settings
    from sevn.paths import Paths
    from sevn.transports.link import LinkSupervisor, _resolve_binary

    runtime_bin = tmp_path / "runtimes" / "sevn-link" / "sevn-link"
    runtime_bin.parent.mkdir(parents=True)
    runtime_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    runtime_bin.chmod(0o755)
    monkeypatch.setenv("SEVN_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("SEVN_RUNTIMES_DIR", str(tmp_path / "runtimes"))
    monkeypatch.delenv("SEVN_LINK__BINARY", raising=False)
    settings = Settings()
    paths = Paths.from_env()
    assert _resolve_binary(settings, paths) == runtime_bin
    hub: Any = None
    supervisor: Any = LinkSupervisor(paths=paths, hub=hub, settings=settings)
    assert supervisor.binary == runtime_bin
    assert supervisor.enabled


def test_edge_config_supervises_link_with_key_file_and_cleans_up(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    binary = _fake_link(home)
    log = home / "fake.log"
    monkeypatch.setenv("FAKE_LINK_LOG", str(log))
    (home / "config.toml").write_text(
        '[secrets]\nbackend = "age-file"\n\n'
        '[http]\nhost = "127.0.0.1"\nport = 8787\n\n'
        "[link]\nenabled = true\n"
        f'binary = "{binary}"\nterm_timeout = 0.3\n\n'
        '[edge]\nurl = "https://edge.example"\n',
        encoding="utf-8",
    )
    with running_app(home, monkeypatch) as (app, _token, _client):
        starts = _wait_until(
            lambda: [row for row in _log_lines(log) if row.get("event") == "start"] or None
        )
        argv = starts[-1]["argv"]
        assert "--edge-url" in argv
        assert argv[argv.index("--edge-url") + 1] == "https://edge.example"
        assert "--host-id" in argv
        identity = app.state.sevn.hub.identity
        assert argv[argv.index("--host-id") + 1] == identity.host_id
        key_path = home / "run" / "link-edge.key"
        assert argv[argv.index("--host-key-file") + 1] == str(key_path)
        assert key_path.is_file()
        assert stat.S_IMODE(key_path.stat().st_mode) == 0o600
        assert key_path.read_text(encoding="ascii").strip() == identity.signing_seed_hex()
    assert not key_path.exists()


def test_no_edge_config_keeps_link_args_unchanged(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    binary = _fake_link(home)
    log = home / "fake.log"
    monkeypatch.setenv("FAKE_LINK_LOG", str(log))
    _write_config(home, binary)
    with running_app(home, monkeypatch):
        starts = _wait_until(
            lambda: [row for row in _log_lines(log) if row.get("event") == "start"] or None
        )
        argv = starts[-1]["argv"]
        assert "--edge-url" not in argv
        assert "--host-id" not in argv
        assert "--host-key-file" not in argv
        assert not (home / "run" / "link-edge.key").exists()
