"""Computer panel host contracts (plan 0075 W1.2)."""

from __future__ import annotations

import asyncio
import base64
import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from support.chat import connected, error_body, load_modules, mint_id, ok, request
from support.computer import SEARCH, computer_host, eventually, places_holding, run_turn
from support.cua import fake_driver
from support.migrations import down_revision_of, revision_ending, script_head
from support.repo import repo_root


async def _bot(client: Any) -> dict[str, Any]:
    created, _ = await request(
        client, "bots.create", {"name": "Screen fixture", "op_id": mint_id("op_")}
    )
    return ok(created)


async def test_sources_reflect_capabilities(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    load_modules("sevn.http")
    async with connected(tmp_path, monkeypatch) as (_, client):
        bot = await _bot(client)
        monkeypatch.setattr("sevn.computer.screen.host_platform", lambda: "darwin")
        monkeypatch.setattr("sevn.computer.screen.screen_recording_allowed", lambda: False)
        mac, _ = await request(client, "screen.sources", {"bot_id": bot["id"]})
        sources = {item["source"]: item for item in ok(mac)["sources"]}
        assert sources["host"]["status"] == "needs_permission"
        assert sources["host"]["available"] is False
        assert sources["host"]["control"] is False

        monkeypatch.setattr("sevn.computer.screen.host_platform", lambda: "linux")
        monkeypatch.setenv("DISPLAY", ":99")
        monkeypatch.setenv("XDG_SESSION_TYPE", "x11")
        monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
        monkeypatch.setattr("sevn.computer.screen.screen_recording_allowed", lambda: True)
        docker, _ = await request(client, "screen.sources", {"bot_id": bot["id"]})
        docker_sources = {item["source"]: item for item in ok(docker)["sources"]}
        assert {"desktop", "browser"} <= set(docker_sources)
        assert docker_sources["desktop"]["available"] is True
        assert docker_sources["desktop"]["status"] == "available"


async def test_session_audit_start_end(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    load_modules("sevn.http")
    async with connected(tmp_path, monkeypatch) as (_, client):
        bot = await _bot(client)
        opened, _ = await request(
            client,
            "screen.open",
            {"bot_id": bot["id"], "source": "browser", "mode": "view"},
        )
        result = ok(opened)
        session_id = result["session_id"]
        assert session_id
        assert isinstance(result["signal"], dict)

        with sqlite3.connect(tmp_path / "sevn.db") as db:
            row = db.execute(
                "SELECT bot_id, source, mode, started_at, ended_at FROM screen_sessions "
                "WHERE id = ?",
                (session_id,),
            ).fetchone()
        assert row is not None
        assert row[:3] == (bot["id"], "browser", "view")
        assert row[3] and row[4] is None

        closed, _ = await request(client, "screen.close", {"session_id": session_id})
        assert ok(closed)["closed"] is True

        with sqlite3.connect(tmp_path / "sevn.db") as db:
            ended = db.execute(
                "SELECT ended_at FROM screen_sessions WHERE id = ?", (session_id,)
            ).fetchone()
            events = [
                json.loads(value)
                for (value,) in db.execute(
                    "SELECT payload FROM events WHERE type IN ('audit', 'screen.session') "
                    "ORDER BY seq"
                )
            ]
        assert ended is not None and ended[0] is not None
        actions = [event for event in events if event.get("session_id") == session_id]
        assert any(event.get("action") == "screen.open" for event in actions)
        assert any(event.get("action") == "screen.close" for event in actions)


async def test_control_requires_owner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from sevn.contracts.frames import parse
    from sevn.protocol.registry import dispatch
    from sevn.protocol.session import Session

    load_modules("sevn.http")
    async with connected(tmp_path, monkeypatch) as (host, client):
        bot = await _bot(client)
        params = {"bot_id": bot["id"], "source": "browser", "mode": "control"}
        req = parse(json.dumps({"t": "req", "id": "r1", "m": "screen.open", "p": params}))
        read_only = Session.for_test(scope="read_only", hub=host.hub)
        result = await dispatch(read_only, req)
        assert result.e is not None
        assert result.e.code == "forbidden"

        member = Session.for_test(scope="member", hub=host.hub)
        member_result = await dispatch(member, req)
        assert member_result.e is not None
        assert member_result.e.code == "forbidden"

        opened, _ = await request(
            client,
            "screen.open",
            {"bot_id": bot["id"], "source": "browser", "mode": "view"},
        )
        session_id = ok(opened)["session_id"]
        for method, payload in (
            ("screen.control", {"session_id": session_id, "on": True}),
            (
                "screen.input",
                {"session_id": session_id, "event": {"t": "move", "x": 0.5, "y": 0.5}},
            ),
        ):
            denied = await dispatch(
                member,
                parse(json.dumps({"t": "req", "id": "r2", "m": method, "p": payload})),
            )
            assert denied.e is not None and denied.e.code == "forbidden"


def test_input_contract_units_and_unicode_chunking() -> None:
    from sevn.computer.control import _utf16_chunks, validate_event

    wheel = validate_event({"t": "wheel", "x": 0.5, "y": 0.5, "dx": 120, "dy": -240})
    assert wheel["dx"] == 120.0 and wheel["dy"] == -240.0
    key = validate_event({"t": "key", "key": "Enter", "mods": ["ctrl", "shift"]})
    assert key == {"t": "key", "key": "Enter", "mods": ["ctrl", "shift"]}
    text = "a" + "😀" * 11 + "z"
    chunks = _utf16_chunks(text)
    assert chunks and all(0 < len(chunk) <= 20 for chunk in chunks)
    units = [unit for chunk in chunks for unit in chunk]
    assert (
        bytes(byte for unit in units for byte in unit.to_bytes(2, "little")).decode("utf-16-le")
        == text
    )
    assert all(not (0xD800 <= chunk[-1] <= 0xDBFF) for chunk in chunks)


def test_mac_display_size_uses_logical_points(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from sevn.computer import screen as screen_service

    class Func:
        restype: object = None
        argtypes: object = None

        def __call__(self, *_args: object) -> object:
            return None

    class MainId(Func):
        def __call__(self, *_args: object) -> object:
            return 1

    class Bounds(Func):
        def __call__(self, *_args: object) -> object:
            return SimpleNamespace(size=SimpleNamespace(width=1512.0, height=982.0))

    class FakeCG:
        CGMainDisplayID = MainId()
        CGDisplayBounds = Bounds()

    monkeypatch.setattr(screen_service.ctypes, "CDLL", lambda _path: FakeCG())
    assert screen_service._mac_display_size() == (1512, 982)


async def test_stop_bot_keeps_pause_while_another_control_session_remains(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    load_modules("sevn.http")
    async with connected(tmp_path, monkeypatch) as (_, client):
        bot = await _bot(client)
        first, _ = await request(
            client,
            "screen.open",
            {"bot_id": bot["id"], "source": "browser", "mode": "control"},
        )
        second, _ = await request(
            client,
            "screen.open",
            {"bot_id": bot["id"], "source": "browser", "mode": "control"},
        )
        first_id = ok(first)["session_id"]
        second_id = ok(second)["session_id"]
        stopped, _ = await request(
            client,
            "screen.stop_bot",
            {"bot_id": bot["id"], "session_id": first_id},
        )
        assert ok(stopped)["cancelled"] in {True, False}
        from sevn.computer.control import is_paused

        assert is_paused(bot["id"]) is True
        await request(client, "screen.close", {"session_id": second_id})
        assert is_paused(bot["id"]) is False


async def test_close_releases_held_keys_and_buttons(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    load_modules("sevn.http")
    released: list[dict[str, object]] = []

    async def fake_inject(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr("sevn.computer.control.inject_input", fake_inject)
    original_release = __import__("sevn.computer.control", fromlist=["release_held"]).release_held

    async def record_release(
        bot_id: str, source: str, session_id: str, width: int, height: int
    ) -> None:
        await original_release(bot_id, source, session_id, width, height)

    async def recording_inject(
        bot_id: str, source: str, event: dict[str, object], width: int, height: int
    ) -> None:
        released.append(dict(event))

    monkeypatch.setattr("sevn.computer.control.inject_input", recording_inject)
    async with connected(tmp_path, monkeypatch) as (_, client):
        bot = await _bot(client)
        opened, _ = await request(
            client,
            "screen.open",
            {"bot_id": bot["id"], "source": "browser", "mode": "control"},
        )
        session_id = ok(opened)["session_id"]
        await request(
            client,
            "screen.input",
            {"session_id": session_id, "event": {"t": "key", "key": "c", "mods": ["meta"]}},
        )
        await request(
            client,
            "screen.input",
            {"session_id": session_id, "event": {"t": "down", "x": 0.5, "y": 0.5, "button": 0}},
        )
        await request(client, "screen.close", {"session_id": session_id})
        assert any(event.get("t") == "key" for event in released)
        assert any(event.get("t") == "up" and event.get("x") == 0.5 for event in released)


async def test_screen_session_rejects_other_owner_connection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from support.memory import handshake, recv_frame, send_req

    load_modules("sevn.http")
    async with connected(tmp_path, monkeypatch) as (host, client):
        bot = await _bot(client)
        opened, _ = await request(
            client,
            "screen.open",
            {"bot_id": bot["id"], "source": "browser", "mode": "control"},
        )
        session_id = ok(opened)["session_id"]
        other, _ = host.open()
        await handshake(other, host.token)
        attempts = (
            ("other-control", "screen.control", {"session_id": session_id, "on": False}),
            (
                "other-input",
                "screen.input",
                {"session_id": session_id, "event": {"t": "move", "x": 0.5, "y": 0.5}},
            ),
            (
                "other-stop",
                "screen.stop_bot",
                {"bot_id": bot["id"], "session_id": session_id},
            ),
            ("other-close", "screen.close", {"session_id": session_id}),
        )
        for req_id, method, params in attempts:
            await send_req(other, req_id, method, params)
            frame: dict[str, Any] | None = None
            for _ in range(30):
                candidate = await recv_frame(other)
                if candidate.get("t") == "res" and candidate.get("id") == req_id:
                    frame = candidate
                    break
            assert frame is not None, f"no response for {method}"
            assert error_body(frame)["code"] == "forbidden"

        with sqlite3.connect(tmp_path / "sevn.db") as db:
            row = db.execute(
                "SELECT ended_at FROM screen_sessions WHERE id = ?", (session_id,)
            ).fetchone()
        assert row is not None and row[0] is None
        from sevn.computer.control import is_paused

        assert is_paused(bot["id"]) is True
        closed, _ = await request(client, "screen.close", {"session_id": session_id})
        assert ok(closed)["closed"] is True
        assert is_paused(bot["id"]) is False


async def test_control_pauses_cua_calls(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    load_modules("sevn.http")
    driver = fake_driver(tmp_path / "driver")
    try:
        original_run = run_turn

        async def run_target(host: Any, script: list[Any]) -> Any:
            return await original_run(host.bot, host.agent, script)

        async with computer_host(tmp_path / "home", monkeypatch, driver) as host:
            opened, _ = await request(
                host.client,
                "screen.open",
                {"bot_id": host.bot.id, "source": "browser", "mode": "control"},
            )
            session_id = ok(opened)["session_id"]
            from sevn.computer.control import is_paused

            assert is_paused(host.bot.id) is True

            paused = await run_target(host, [SEARCH, ("list_windows", {})])
            [value] = paused.returned("list_windows")
            assert value["error"] == "paused_by_user"
            assert driver.tool_calls() == []

            released, _ = await request(
                host.client,
                "screen.control",
                {"session_id": session_id, "on": False},
            )
            assert ok(released)["control"] is False
            assert is_paused(host.bot.id) is False
            resumed = await run_target(host, [SEARCH, ("list_windows", {})])
            [value] = resumed.returned("list_windows")
            assert "paused_by_user" not in json.dumps(value)
            assert [call["tool"] for call in driver.tool_calls()] == ["list_windows"]
    finally:
        driver.cleanup()


async def test_stop_bot_cancels_driving_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    load_modules("sevn.http")
    driver = fake_driver(tmp_path / "driver")
    try:
        async with computer_host(tmp_path / "home", monkeypatch, driver) as host:
            opened, _ = await request(
                host.client,
                "screen.open",
                {"bot_id": host.bot.id, "source": "browser", "mode": "control"},
            )
            session_id = ok(opened)["session_id"]
            stopped, _ = await request(
                host.client,
                "screen.stop_bot",
                {"bot_id": host.bot.id, "session_id": session_id},
            )
            result = ok(stopped)
            assert result["cancelled"] is True
            assert result["turn_id"] == host.turn_id
            assert result["status"] == "cancelled"
            with sqlite3.connect(host.home / "sevn.db") as db:
                status = db.execute(
                    "SELECT status FROM turns WHERE id = ?", (host.turn_id,)
                ).fetchone()
            assert status is not None and status[0] == "cancelled"
            from sevn.computer.control import is_paused

            assert is_paused(host.bot.id) is False
    finally:
        driver.cleanup()


async def test_screen_errors_use_declared_protocol_codes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from typing import get_args

    from sevn.contracts.errors import ErrorCode

    load_modules("sevn.http")
    declared = set(get_args(ErrorCode.__value__))
    async with connected(tmp_path, monkeypatch) as (_, client):
        bot = await _bot(client)
        monkeypatch.setattr("sevn.computer.screen.host_platform", lambda: "darwin")
        monkeypatch.setattr("sevn.computer.screen.screen_recording_allowed", lambda: False)
        denied, _ = await request(
            client,
            "screen.open",
            {"bot_id": bot["id"], "source": "host", "mode": "view"},
        )
        body = error_body(denied)
        assert body["code"] == "needs_permission"
        assert body["code"] in declared
        missing, _ = await request(
            client,
            "screen.input",
            {
                "session_id": "scr_missing",
                "event": {"t": "move", "x": 0.5, "y": 0.5},
            },
        )
        assert error_body(missing)["code"] == "not_found"
        assert error_body(missing)["code"] in declared


async def test_snapshot_fallback_jpeg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    load_modules("sevn.http")
    async with connected(tmp_path, monkeypatch) as (_, client):
        bot = await _bot(client)
        frame, _ = await request(client, "screen.snapshot", {"bot_id": bot["id"], "source": "host"})
        result = ok(frame)
        assert result["mime"] == "image/jpeg"
        data = base64.b64decode(result["data"], validate=True)
        assert data.startswith(b"\xff\xd8")
        assert int(result["width"]) > 0 and int(result["height"]) > 0


async def test_input_text_not_audited(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    load_modules("sevn.http")
    driver = fake_driver(tmp_path / "driver")
    typed_text = "not-a-secret-typed-text-abcdef0123456789"
    injected: list[dict[str, Any]] = []

    async def fake_inject(*_args: Any, **_kwargs: Any) -> None:
        injected.append({"ok": True})

    monkeypatch.setattr("sevn.computer.control.inject_input", fake_inject)
    try:
        async with computer_host(tmp_path / "home", monkeypatch, driver) as host:
            opened, _ = await request(
                host.client,
                "screen.open",
                {"bot_id": host.bot.id, "source": "browser", "mode": "control"},
            )
            session_id = ok(opened)["session_id"]
            sent, _ = await request(
                host.client,
                "screen.input",
                {"session_id": session_id, "event": {"t": "text", "text": typed_text}},
            )
            assert ok(sent)["ok"] is True
            assert injected
            assert places_holding(host.home, typed_text) == []
    finally:
        driver.cleanup()


async def test_paste_limit_64k_and_normalized_bounds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    load_modules("sevn.http")
    driver = fake_driver(tmp_path / "driver")
    injected: list[dict[str, Any]] = []

    async def fake_inject(*_args: Any, **_kwargs: Any) -> None:
        injected.append({"ok": True})

    monkeypatch.setattr("sevn.computer.control.inject_input", fake_inject)
    try:
        async with computer_host(tmp_path / "home", monkeypatch, driver) as host:
            opened, _ = await request(
                host.client,
                "screen.open",
                {"bot_id": host.bot.id, "source": "browser", "mode": "control"},
            )
            session_id = ok(opened)["session_id"]
            ok_text, _ = await request(
                host.client,
                "screen.input",
                {"session_id": session_id, "event": {"t": "paste", "text": "x" * 65536}},
            )
            ok(ok_text)
            too_big, _ = await request(
                host.client,
                "screen.input",
                {"session_id": session_id, "event": {"t": "paste", "text": "x" * 65537}},
            )
            assert error_body(too_big)["code"] == "invalid_params"
            outside, _ = await request(
                host.client,
                "screen.input",
                {"session_id": session_id, "event": {"t": "move", "x": 1.5, "y": 0.5}},
            )
            assert error_body(outside)["code"] == "invalid_params"
    finally:
        driver.cleanup()


async def test_session_ends_when_owner_closes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Closing the session or dropping the link releases held control and audits the end."""
    from support.memory import handshake, recv_frame, send_req

    load_modules("sevn.http")
    async with connected(tmp_path, monkeypatch) as (host, client):
        bot = await _bot(client)
        second, second_session = host.open()
        await handshake(second, host.token)
        await send_req(
            second,
            "open-1",
            "screen.open",
            {"bot_id": bot["id"], "source": "browser", "mode": "control"},
        )
        response = await recv_frame(second)
        session_id = ok(response)["session_id"]
        from sevn.computer.control import is_paused

        assert is_paused(bot["id"]) is True
        await second_session.close(1000, "closed")
        with sqlite3.connect(tmp_path / "sevn.db") as db:
            ended = db.execute(
                "SELECT ended_at FROM screen_sessions WHERE id = ?", (session_id,)
            ).fetchone()
        assert ended is not None and ended[0] is not None
        assert is_paused(bot["id"]) is False
        with sqlite3.connect(tmp_path / "sevn.db") as db:
            events = [
                json.loads(value)
                for (value,) in db.execute(
                    "SELECT payload FROM events WHERE type = 'audit' ORDER BY seq"
                )
            ]
        assert any(
            event.get("session_id") == session_id and event.get("action") == "screen.close"
            for event in events
        )


async def test_pause_blocks_mcp_bridge_and_claude(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from support.bridge import bridge_client

    load_modules("sevn.http")
    driver = fake_driver(tmp_path / "driver")
    try:
        async with computer_host(tmp_path / "home", monkeypatch, driver) as host:
            opened, _ = await request(
                host.client,
                "screen.open",
                {"bot_id": host.bot.id, "source": "browser", "mode": "control"},
            )
            session_id = ok(opened)["session_id"]
            async with bridge_client(host) as bridge:
                failed, answer = await bridge.call("list_windows", {})
            assert failed is True
            assert answer["error"] == "paused_by_user"
            assert driver.tool_calls() == []

            freed, _ = await request(
                host.client, "screen.control", {"session_id": session_id, "on": False}
            )
            assert ok(freed)["paused"] is False
            async with bridge_client(host) as bridge:
                failed, answer = await bridge.call("list_windows", {})
            assert failed is False, answer
            assert [call["tool"] for call in driver.tool_calls()] == ["list_windows"]
    finally:
        driver.cleanup()


async def test_pause_blocks_claude_gate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from support.claude_turn import claude_turn, computer_call

    load_modules("sevn.http")
    driver = fake_driver(tmp_path / "driver")
    try:
        async with computer_host(
            tmp_path / "home", monkeypatch, driver, runtime="claude", access="full"
        ) as host:
            opened, _ = await request(
                host.client,
                "screen.open",
                {"bot_id": host.bot.id, "source": "browser", "mode": "control"},
            )
            assert ok(opened)["session_id"]
            fake = await claude_turn(host, [computer_call("list_windows", {})])
            [result] = fake.tool_results
            assert result["is_error"]
            assert driver.tool_calls() == []
    finally:
        driver.cleanup()


async def test_pause_stops_call_waiting_for_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from support.bridge import bridge_client

    load_modules("sevn.http")
    monkeypatch.setattr("sevn.computer.approvals._WAIT_S", 5.0)
    driver = fake_driver(tmp_path / "driver")
    try:
        async with computer_host(tmp_path / "home", monkeypatch, driver) as host:
            async with bridge_client(host) as bridge:
                task = asyncio.create_task(bridge.call("kill_app", {"pid": 502}))

                async def waiting_cards() -> list[dict[str, Any]]:
                    return host.cards("waiting")

                cards = await eventually(waiting_cards)
                assert cards, "approval card was not shown"
                opened, _ = await request(
                    host.client,
                    "screen.open",
                    {"bot_id": host.bot.id, "source": "browser", "mode": "control"},
                )
                assert ok(opened)["session_id"]
                await host.answer(cards[0], "approve")
                failed, answer = await asyncio.wait_for(task, timeout=5)
            assert failed is True
            assert answer["error"] == "paused_by_user"
            assert driver.tool_calls("kill_app") == []
    finally:
        driver.cleanup()


# --- K-MIG --------------------------------------------------------------------


def test_migrations_single_head() -> None:
    versions = repo_root() / "host" / "src" / "sevn" / "store" / "migrations" / "versions"
    assert len(list(versions.glob("*_screen_sessions.py"))) == 1
    ours = revision_ending("_screen_sessions")
    assert script_head()
    assert down_revision_of(ours) == "0019_browser_computer"


def test_upgrade_from_previous_head(tmp_path: Path) -> None:
    from alembic import command
    from sevn.store.db import _alembic_config

    path = tmp_path / "previous.db"
    config = _alembic_config()
    config.set_main_option("sqlalchemy.url", f"sqlite:///{path}")
    command.upgrade(config, "0019_browser_computer")
    with sqlite3.connect(path) as db:
        db.execute(
            """
            INSERT INTO bots (id, name, title, scope, instructions, avatar, runtime,
                model, access, approval_policy, workspace_path, paused, can_create_bots,
                created_by, created_at, updated_at)
            VALUES ('bot_fixture', 'Fixture', '', '', '', '', 'pydantic_ai', '', 'workspace',
                'ask', 'workspace', 0, 0, 'owner',
                '2026-01-01 09:00:00', '2026-01-01 09:00:00')
            """
        )
        db.commit()
    command.upgrade(config, "head")
    with sqlite3.connect(path) as db:
        kept = db.execute("SELECT id FROM bots").fetchall()
        tables = {name for (name,) in db.execute("SELECT name FROM sqlite_master")}
        columns = {item[1] for item in db.execute("PRAGMA table_info(screen_sessions)")}
    assert kept == [("bot_fixture",)]
    assert "screen_sessions" in tables
    assert {"id", "bot_id", "device_id", "source", "mode", "started_at", "ended_at"} <= columns
    command.downgrade(config, "0019_browser_computer")
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT id FROM bots").fetchall() == [("bot_fixture",)]
        tables = {name for (name,) in db.execute("SELECT name FROM sqlite_master")}
    assert "screen_sessions" not in tables
