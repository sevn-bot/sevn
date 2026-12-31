"""Computer panel host contracts (plan 0075 W1.2)."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import sqlite3
import sys
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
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


async def _until(done: Callable[[], bool]) -> None:
    for _ in range(500):
        if done():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("the expected state was not reached")


def _stub_screen_link(monkeypatch: pytest.MonkeyPatch) -> None:
    class StubLink:
        enabled = True

        async def screen_attach(self, session: object, attach: bool) -> None:
            return None

    monkeypatch.setattr("sevn.transports.link.active", lambda: StubLink())


_SHIFT_CODE, _ALTGR_CODE = 50, 92


def _ascii_us_levels() -> dict[int, tuple[int, ...]]:
    """A US keyboard: every ASCII key at its own keycode, with its shifted character."""
    shifted = dict(zip("1234567890-=[]\\;',./`", '!@#$%^&*()_+{}|:"<>?~', strict=True))
    levels = {0x20: (0x20,), 36: (0xFF0D,), 23: (0xFF09,)}
    for char in "abcdefghijklmnopqrstuvwxyz":
        levels[ord(char)] = (ord(char), ord(char.upper()))
    for char, upper in shifted.items():
        levels[ord(char) + 100] = (ord(char), ord(upper))
    return levels


def _install_keymap(x11: Any, levels: dict[int, tuple[int, ...]], *, locked: int = 0) -> None:
    """Give a fake libX11 a layout: keycode -> keysyms at none, Shift, AltGr, Shift+AltGr."""
    altgr_mask = 0x80

    class Call:
        restype: object = None
        argtypes: object = None

        def __init__(self, fn: Callable[..., int]) -> None:
            self._fn = fn

        def __call__(self, *args: Any) -> int:
            return self._fn(*args)

    def keycodes(_display: object, first: Any, last: Any) -> int:
        first._obj.value, last._obj.value = 8, 255
        return 1

    def state(_display: object, _device: int, out: Any) -> int:
        out[9] = locked
        return 0

    def lookup(_display: object, code: int, mods: int, _consumed: Any, out: Any) -> int:
        syms = levels.get(code, ())
        level = (1 if mods & 1 else 0) + (2 if mods & altgr_mask else 0)
        if locked & 2 and level < 2 and syms and chr(syms[0]).isalpha():
            level = 1 - level
        out._obj.value = syms[level] if level < len(syms) else 0
        return int(level < len(syms))

    def keycode(_display: object, sym: int) -> int:
        if sym == 0xE1:
            return _SHIFT_CODE
        if sym == 0xFE03:
            return _ALTGR_CODE
        return next((code for code, syms in levels.items() if sym in syms), 0)

    x11.XDisplayKeycodes = Call(keycodes)
    x11.XkbGetState = Call(state)
    x11.XkbKeysymToModifiers = Call(lambda _display, _sym: altgr_mask)
    x11.XkbLookupKeySym = Call(lookup)
    if levels:
        x11.XKeysymToKeycode = Call(keycode)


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


async def test_key_tap_and_close_releases_held_buttons(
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
        assert released == [{"t": "key", "key": "c", "mods": ["meta"]}]
        await request(
            client,
            "screen.input",
            {"session_id": session_id, "event": {"t": "down", "x": 0.5, "y": 0.5, "button": 0}},
        )
        released.clear()
        await request(client, "screen.close", {"session_id": session_id})
        assert all(event.get("t") != "key" for event in released), "key taps are not held"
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

            risky = await run_target(host, [SEARCH, ("kill_app", {"pid": 502})])
            [blocked] = risky.returned("kill_app")
            assert blocked["error"] == "paused_by_user"
            assert risky.approvals() == [], "paused risky calls must not ask for approval"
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


@pytest.mark.parametrize("status", ["running", "waiting", "queued"])
async def test_stop_bot_cancels_turns_without_a_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    from datetime import UTC, datetime, timedelta

    from sevn.domain.agents import AgentService
    from sevn.domain.session import open_session
    from sevn.memory.store import MemoryStore
    from sevn.runtime import worker as worker_module
    from sevn.store.models import (
        AgentLock,
        Job,
        PendingRequest,
        Turn,
    )

    load_modules("sevn.http")
    async with connected(tmp_path, monkeypatch) as (_host, client):
        bot = await _bot(client)
        agent = await AgentService().spawn(str(bot["id"]))
        turn_id = mint_id("turn_")
        job_id = mint_id("job_")
        pending_id = mint_id("pnd_")
        now = datetime.now(UTC)
        async with open_session() as session:
            session.add(
                Job(
                    id=job_id,
                    to_bot_id=bot["id"],
                    agent_id=agent.id,
                    route_decision_id=None,
                    origin="user",
                    text="stop this turn",
                    attachments=[],
                    reply_to=None,
                    expects_reply=False,
                    hop=0,
                    status="started" if status == "running" else "queued",
                    created_at=now,
                    started_at=now if status == "running" else None,
                    finished_at=None,
                )
            )
            session.add(
                Turn(
                    id=turn_id,
                    agent_id=agent.id,
                    thread_id=agent.thread_id,
                    job_ids=[job_id],
                    status=status,
                    model="test",
                    usage={},
                    model_messages=None,
                    started_at=now,
                    finished_at=None,
                )
            )
            if status in {"running", "waiting"}:
                session.add(
                    AgentLock(
                        path=f"shared/{turn_id}.txt",
                        agent_id=agent.id,
                        acquired_at=now,
                        expires_at=now + timedelta(minutes=10),
                    )
                )
            await session.flush()
            if status == "waiting":
                session.add(
                    PendingRequest(
                        id=pending_id,
                        turn_id=turn_id,
                        agent_id=agent.id,
                        kind="approval",
                        tool_call_id="call_1",
                        payload={"name": "shell", "args": {"command": "echo hi"}},
                        status="waiting",
                        created_at=now,
                    )
                )
            await session.commit()
        assert worker_module.current() is None
        if status == "waiting":
            await MemoryStore().save(
                str(bot["id"]),
                "staged memory from the cancelled wait",
                tier="pinned",
                origin="bot",
                turn_id=turn_id,
            )

        stopped, _ = await request(client, "screen.stop_bot", {"bot_id": bot["id"]})
        result = ok(stopped)
        assert result == {
            "turn_id": turn_id,
            "status": "cancelled",
            "cancelled": True,
        }
        with sqlite3.connect(tmp_path / "sevn.db") as db:
            turn_row = db.execute(
                "SELECT status, finished_at FROM turns WHERE id = ?", (turn_id,)
            ).fetchone()
            job_row = db.execute(
                "SELECT status, finished_at FROM jobs WHERE id = ?", (job_id,)
            ).fetchone()
            locks = db.execute(
                "SELECT COUNT(*) FROM agent_locks WHERE agent_id = ?", (agent.id,)
            ).fetchone()
            events = [
                json.loads(payload)
                for (payload,) in db.execute(
                    "SELECT payload FROM events WHERE type = 'turn.finished'"
                )
            ]
            pending = (
                db.execute(
                    "SELECT status, answer FROM pending_requests WHERE id = ?",
                    (pending_id,),
                ).fetchone()
                if status == "waiting"
                else None
            )
        assert turn_row is not None and turn_row[0] == "cancelled"
        assert turn_row[1] is not None
        assert job_row is not None and job_row[0] == "cancelled"
        assert job_row[1] is not None
        if status in {"running", "waiting"}:
            assert locks is not None and locks[0] == 0
        assert any(
            item.get("turn_id") == turn_id or item.get("id") == turn_id for item in events
        ), "cancelling must emit turn.finished"
        if pending is not None:
            assert pending[0] == "resolved"
            assert pending[1] is not None and "failed" in str(pending[1])
        await MemoryStore().commit(turn_id)
        with sqlite3.connect(tmp_path / "sevn.db") as db:
            memories = db.execute(
                "SELECT COUNT(*) FROM memories WHERE bot_id = ?", (bot["id"],)
            ).fetchone()
        assert memories is not None and memories[0] == 0


@pytest.mark.parametrize(
    ("failure", "code", "message"),
    [
        (
            "runtime",
            "internal",
            "could not stop the bot; its turn may still be running",
        ),
        ("domain", "not_found", "turn not found"),
    ],
)
async def test_stop_bot_cancel_failure_releases_control_and_returns_typed_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
    code: str,
    message: str,
) -> None:
    from sevn.computer import indicator
    from sevn.computer.control import is_paused
    from sevn.domain.agents import AgentService
    from sevn.domain.errors import DomainError
    from sevn.runtime import worker as worker_module
    from support.chat import insert_job, insert_turn

    load_modules("sevn.http")
    async with connected(tmp_path, monkeypatch) as (_host, client):
        bot = await _bot(client)
        agent = await AgentService().spawn(str(bot["id"]))
        job_id = await insert_job(
            tmp_path,
            bot_id=str(bot["id"]),
            agent_id=agent.id,
            text="stop me",
            status="started",
        )
        turn_id = await insert_turn(
            tmp_path,
            agent_id=agent.id,
            thread_id=agent.thread_id,
            job_id=job_id,
            status="running",
        )
        opened, _ = await request(
            client,
            "screen.open",
            {"bot_id": bot["id"], "source": "browser", "mode": "control"},
        )
        session_id = ok(opened)["session_id"]
        assert is_paused(bot["id"]) is True
        assert any(item["session_id"] == session_id for item in indicator.active())

        async def failing_cancel(_hub: object, _turn_id: str) -> str:
            if failure == "domain":
                raise DomainError("not_found", message)
            raise RuntimeError("worker exploded")

        monkeypatch.setattr(worker_module, "cancel_turn", failing_cancel)
        stopped, _ = await request(
            client,
            "screen.stop_bot",
            {"bot_id": bot["id"], "session_id": session_id},
        )
        body = error_body(stopped)
        assert body["code"] == code
        assert body["message"] == message

        assert is_paused(bot["id"]) is False
        assert not any(item.get("session_id") == session_id for item in indicator.active())
        with sqlite3.connect(tmp_path / "sevn.db") as db:
            session_row = db.execute(
                "SELECT ended_at FROM screen_sessions WHERE id = ?", (session_id,)
            ).fetchone()
            turn_row = db.execute("SELECT status FROM turns WHERE id = ?", (turn_id,)).fetchone()
            audit_rows = [
                json.loads(payload)
                for (payload,) in db.execute("SELECT payload FROM events WHERE type = 'audit'")
            ]
        assert session_row is not None and session_row[0] is not None
        assert turn_row is not None and turn_row[0] == "running"
        assert any(
            item.get("action") == "screen.close" and item.get("session_id") == session_id
            for item in audit_rows
        )


@pytest.mark.parametrize("active_status", ["running", "waiting"])
async def test_stop_bot_prefers_active_turn_over_later_queued_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, active_status: str
) -> None:
    from datetime import UTC, datetime, timedelta

    from sevn.domain.agents import AgentService
    from sevn.domain.session import open_session
    from sevn.store.models import AgentLock, Job, PendingRequest, Turn

    load_modules("sevn.http")
    async with connected(tmp_path, monkeypatch) as (_host, client):
        bot = await _bot(client)
        agent = await AgentService().spawn(str(bot["id"]))
        now = datetime.now(UTC)
        active_id = mint_id("turn_")
        queued_id = mint_id("turn_")
        async with open_session() as session:
            session.add_all(
                [
                    Job(
                        id=mint_id("job_"),
                        to_bot_id=bot["id"],
                        agent_id=agent.id,
                        route_decision_id=None,
                        origin="user",
                        text="active",
                        attachments=[],
                        reply_to=None,
                        expects_reply=False,
                        hop=0,
                        status="started" if active_status == "running" else "queued",
                        created_at=now,
                        started_at=now if active_status == "running" else None,
                        finished_at=None,
                    ),
                ]
            )
            session.add(
                Turn(
                    id=active_id,
                    agent_id=agent.id,
                    thread_id=agent.thread_id,
                    job_ids=[],
                    status=active_status,
                    model="test",
                    usage={},
                    model_messages=None,
                    started_at=now - timedelta(minutes=1),
                    finished_at=None,
                )
            )
            session.add(
                Turn(
                    id=queued_id,
                    agent_id=agent.id,
                    thread_id=agent.thread_id,
                    job_ids=[],
                    status="queued",
                    model="test",
                    usage={},
                    model_messages=None,
                    started_at=now + timedelta(minutes=1),
                    finished_at=None,
                )
            )
            if active_status == "running":
                session.add(
                    AgentLock(
                        path=f"shared/{active_id}.txt",
                        agent_id=agent.id,
                        acquired_at=now,
                        expires_at=now + timedelta(minutes=10),
                    )
                )
            else:
                await session.flush()
                session.add(
                    PendingRequest(
                        id=mint_id("pnd_"),
                        turn_id=active_id,
                        agent_id=agent.id,
                        kind="approval",
                        tool_call_id="call_1",
                        payload={"name": "shell", "args": {"command": "echo hi"}},
                        status="waiting",
                        created_at=now,
                    )
                )
            await session.commit()
        stopped, _ = await request(client, "screen.stop_bot", {"bot_id": bot["id"]})
        result = ok(stopped)
        assert result["turn_id"] == active_id
        assert result["cancelled"] is True
        with sqlite3.connect(tmp_path / "sevn.db") as db:
            statuses = dict(
                db.execute(
                    "SELECT id, status FROM turns WHERE id IN (?, ?)", (active_id, queued_id)
                )
            )
        assert statuses == {active_id: "cancelled", queued_id: "queued"}


async def test_stop_bot_without_session_stops_another_connections_view(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.computer import indicator
    from sevn.computer.control import is_paused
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
        await send_req(other, "other-stop", "screen.stop_bot", {"bot_id": bot["id"]})
        reply: dict[str, Any] | None = None
        for _ in range(50):
            candidate = await recv_frame(other)
            if candidate.get("t") == "res" and candidate.get("id") == "other-stop":
                reply = candidate
                break
        assert reply is not None and "e" not in reply
        assert is_paused(bot["id"]) is False
        assert not any(item.get("session_id") == session_id for item in indicator.active())
        with sqlite3.connect(tmp_path / "sevn.db") as db:
            row = db.execute(
                "SELECT ended_at FROM screen_sessions WHERE id = ?", (session_id,)
            ).fetchone()
        assert row is not None and row[0] is not None


@pytest.mark.parametrize("step", ["indicator", "audit", "attach"])
@pytest.mark.parametrize("ending", ["stop_bot", "end_video"])
async def test_open_screen_refuses_a_view_that_ended_while_opening(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, step: str, ending: str
) -> None:
    from sevn.computer import audit, indicator
    from sevn.computer import screen as screen_service
    from sevn.computer.control import is_paused
    from support.memory import handshake

    load_modules("sevn.http")
    _stub_screen_link(monkeypatch)
    monkeypatch.setattr(screen_service, "host_platform", lambda: "darwin")
    monkeypatch.setenv("SEVN_SCREEN__TEST_PATTERN", "true")
    async with connected(tmp_path, monkeypatch) as (host, client):
        bot = await _bot(client)
        other, session = host.open()
        await handshake(other, host.token)
        ended: list[str] = []

        async def end_view() -> None:
            if ended:
                return
            [live] = screen_service._sessions.values()
            ended.append(live.session_id)
            if ending == "stop_bot":
                await screen_service.stop_bot(session, bot_id=bot["id"])
            else:
                await screen_service.end_video_sessions(live.owner)

        target, name = {
            "indicator": (indicator, "show"),
            "audit": (audit, "record"),
            "attach": (screen_service, "_sync_owner_attach"),
        }[step]
        original = getattr(target, name)

        async def ends_meanwhile(*args: object, **kwargs: object) -> object:
            result = await original(*args, **kwargs)
            await end_view()
            return result

        monkeypatch.setattr(target, name, ends_meanwhile)
        response, _ = await request(
            client, "screen.open", {"bot_id": bot["id"], "source": "host", "mode": "control"}
        )
        assert ended
        assert error_body(response)["code"] == "not_found"
        assert screen_service._sessions == {}
        assert is_paused(bot["id"]) is False
        assert indicator.active() == []


async def test_closing_releases_a_browser_button_after_the_assist_ended(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    load_modules("sevn.http")
    dispatched: list[dict[str, object]] = []
    assisting = True

    async def fake_dispatch(_session: object, event: dict[str, object]) -> None:
        dispatched.append(event)

    async def fake_view(_bot_id: str) -> object:
        return object()

    async def enabled(_bot_id: str) -> None:
        return None

    monkeypatch.setattr("sevn.browser.assist.is_interactive", lambda _bot: assisting)
    monkeypatch.setattr("sevn.browser.assist.dispatch_input", fake_dispatch)
    monkeypatch.setattr("sevn.browser.tools.view_session", fake_view)
    monkeypatch.setattr("sevn.browser.tools.require_browser_enabled", enabled)
    async with connected(tmp_path, monkeypatch) as (_, client):
        bot = await _bot(client)
        opened, _ = await request(
            client,
            "screen.open",
            {"bot_id": bot["id"], "source": "browser", "mode": "control"},
        )
        session_id = ok(opened)["session_id"]

        async def send(event: dict[str, object]) -> dict[str, Any]:
            response, _ = await request(
                client, "screen.input", {"session_id": session_id, "event": event}
            )
            return response

        ok(await send({"t": "down", "x": 0.5, "y": 0.5, "button": 0}))
        assert [item["type"] for item in dispatched] == ["down"]
        assisting = False
        # The user's own input is still refused: only the release is let through.
        refused = await send({"t": "down", "x": 0.5, "y": 0.5, "button": 2})
        assert error_body(refused)["code"] == "not_interactive"
        closed, _ = await request(client, "screen.close", {"session_id": session_id})
        assert ok(closed)["closed"] is True
    assert [(item["type"], str(item.get("button"))) for item in dispatched] == [
        ("down", "0"),
        ("up", "0"),
    ]


async def test_giving_up_control_keeps_the_pause_of_a_view_that_just_took_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.computer import screen as screen_service
    from sevn.computer.control import is_paused, set_paused

    load_modules("sevn.http")
    async with connected(tmp_path, monkeypatch) as (_host, client):
        bot = await _bot(client)
        ids: list[str] = []
        for mode in ("control", "view"):
            opened, _ = await request(
                client, "screen.open", {"bot_id": bot["id"], "source": "browser", "mode": mode}
            )
            ids.append(ok(opened)["session_id"])
        first, second = ids
        original = screen_service._uninterrupted

        async def second_takes_control(work: Any) -> Any:
            result = await original(work)
            screen_service._sessions[second].control_on = True
            set_paused(bot["id"], True)
            return result

        monkeypatch.setattr(screen_service, "_uninterrupted", second_takes_control)
        released, _ = await request(client, "screen.control", {"session_id": first, "on": False})
        monkeypatch.setattr(screen_service, "_uninterrupted", original)
        reply = ok(released)
        assert (reply["control"], reply["paused"]) == (False, True)
        assert is_paused(bot["id"]) is True
        await request(client, "screen.close", {"session_id": second})
        assert is_paused(bot["id"]) is False


async def test_open_screen_cleans_up_when_indicator_show_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.computer import indicator
    from sevn.computer import screen as screen_service
    from sevn.computer.control import is_paused

    load_modules("sevn.http")

    async def failing_show(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("indicator unavailable")

    monkeypatch.setattr(indicator, "show", failing_show)
    async with connected(tmp_path, monkeypatch) as (_host, client):
        bot = await _bot(client)
        response, _ = await request(
            client,
            "screen.open",
            {"bot_id": bot["id"], "source": "browser", "mode": "control"},
        )
        assert error_body(response)["code"] == "internal"
        assert screen_service._sessions == {}
        assert is_paused(bot["id"]) is False
        assert not any(item.get("bot_id") == bot["id"] for item in indicator.active())
        with sqlite3.connect(tmp_path / "sevn.db") as db:
            rows = db.execute("SELECT ended_at FROM screen_sessions").fetchall()
        assert rows and all(row[0] is not None for row in rows)


async def test_open_screen_cleans_up_when_connection_closes_before_hook(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.computer import screen as screen_service
    from sevn.computer.control import is_paused
    from sevn.contracts.errors import ProtocolError
    from support.memory import handshake

    load_modules("sevn.http")
    async with connected(tmp_path, monkeypatch) as (host, client):
        bot = await _bot(client)
        other, session = host.open()
        await handshake(other, host.token)
        original_dimensions = screen_service._source_dimensions

        async def close_before_sizing(
            bot_id: str, source: str, settings: object
        ) -> tuple[int, int] | None:
            await session.close(1000, "client closed")
            return await original_dimensions(bot_id, source, settings)  # type: ignore[arg-type]

        monkeypatch.setattr(screen_service, "_source_dimensions", close_before_sizing)
        with pytest.raises(ProtocolError) as caught:
            await screen_service.open_screen(
                session, bot_id=bot["id"], source="browser", mode="control"
            )
        assert caught.value.code == "forbidden"
        assert screen_service._sessions == {}
        assert is_paused(bot["id"]) is False
        with sqlite3.connect(tmp_path / "sevn.db") as db:
            rows = db.execute("SELECT ended_at FROM screen_sessions").fetchall()
        assert rows == []


async def test_send_input_aborts_when_session_closes_during_dimension_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.computer import control
    from sevn.computer import screen as screen_service
    from sevn.computer.control import is_paused

    load_modules("sevn.http")
    injected: list[object] = []

    async def fake_inject(*args: object) -> None:
        injected.append(args)

    monkeypatch.setattr(control, "inject_input", fake_inject)
    async with connected(tmp_path, monkeypatch) as (_host, client):
        bot = await _bot(client)
        opened, _ = await request(
            client,
            "screen.open",
            {"bot_id": bot["id"], "source": "browser", "mode": "control"},
        )
        session_id = ok(opened)["session_id"]
        original = screen_service._refresh_live_dimensions
        first = True

        async def close_mid_refresh(live: Any) -> tuple[int, int]:
            nonlocal first
            if first:
                first = False
                await original(live)
                await screen_service._finish(session_id, reason="closed")
                return live.width, live.height
            return await original(live)

        monkeypatch.setattr(screen_service, "_refresh_live_dimensions", close_mid_refresh)
        response, _ = await request(
            client,
            "screen.input",
            {
                "session_id": session_id,
                "event": {"t": "down", "x": 0.5, "y": 0.5, "button": 0},
            },
        )
        assert error_body(response)["code"] == "not_found"
        assert injected == []
        assert screen_service._sessions == {}
        assert is_paused(bot["id"]) is False
        assert session_id not in control._held


async def test_injection_and_release_are_serialized_per_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.computer import control
    from sevn.computer.control import is_paused
    from support.memory import handshake

    load_modules("sevn.http")
    order: list[str] = []
    started = asyncio.Event()
    release = asyncio.Event()

    async def blocking_inject(
        _bot_id: str,
        _source: str,
        event: dict[str, object],
        _width: int,
        _height: int,
    ) -> None:
        kind = str(event["t"])
        if kind == "down":
            order.append("down-start")
            started.set()
            await release.wait()
            order.append("down-end")
        else:
            order.append(kind)

    monkeypatch.setattr(control, "inject_input", blocking_inject)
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
        input_task = asyncio.create_task(
            request(
                client,
                "screen.input",
                {
                    "session_id": session_id,
                    "event": {"t": "down", "x": 0.5, "y": 0.5, "button": 0},
                },
            )
        )
        await asyncio.wait_for(started.wait(), timeout=2)
        stop_task = asyncio.create_task(request(other, "screen.stop_bot", {"bot_id": bot["id"]}))
        await asyncio.sleep(0.05)
        assert order == ["down-start"], "release must wait for the in-flight down"
        release.set()
        await asyncio.wait_for(input_task, timeout=2)
        await asyncio.wait_for(stop_task, timeout=2)
        assert order == ["down-start", "down-end", "up"]
        assert is_paused(bot["id"]) is False
        assert session_id not in control._held


async def test_failed_down_injection_rolls_back_new_held_button(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.computer import control
    from sevn.computer import screen as screen_service
    from sevn.computer.control import is_paused
    from sevn.computer.errors import ComputerError
    from sevn.contracts.errors import ProtocolError
    from support.memory import handshake

    load_modules("sevn.http")
    events: list[dict[str, object]] = []

    async def failing_inject(
        _bot_id: str,
        _source: str,
        event: dict[str, object],
        _width: int,
        _height: int,
    ) -> None:
        events.append(dict(event))
        if event["t"] == "down":
            raise ComputerError("unsupported_platform", "no pointer backend")

    monkeypatch.setattr(control, "inject_input", failing_inject)
    async with connected(tmp_path, monkeypatch) as (host, client):
        bot = await _bot(client)
        other, server_session = host.open()
        await handshake(other, host.token)
        opened, _ = await request(
            other,
            "screen.open",
            {"bot_id": bot["id"], "source": "browser", "mode": "control"},
        )
        session_id = ok(opened)["session_id"]
        with pytest.raises(ProtocolError) as caught:
            await screen_service.send_input(
                server_session,
                session_id=session_id,
                event={"t": "down", "x": 0.5, "y": 0.5, "button": 0},
            )
        assert caught.value.code == "unsupported_platform"
        assert session_id not in control._held
        assert session_id not in control._held_points
        closed, _ = await request(other, "screen.close", {"session_id": session_id})
        assert ok(closed)["closed"] is True
        assert [event["t"] for event in events] == ["down"]
        assert is_paused(bot["id"]) is False


async def test_failed_down_injection_keeps_an_already_held_button(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.computer import control
    from sevn.computer import screen as screen_service
    from sevn.computer.control import is_paused
    from sevn.contracts.errors import ProtocolError
    from support.memory import handshake

    load_modules("sevn.http")
    events: list[dict[str, object]] = []
    downs = 0

    async def failing_second_inject(
        _bot_id: str,
        _source: str,
        event: dict[str, object],
        _width: int,
        _height: int,
    ) -> None:
        nonlocal downs
        events.append(dict(event))
        if event["t"] == "down":
            downs += 1
            if downs == 2:
                raise RuntimeError("pointer backend failed")

    monkeypatch.setattr(control, "inject_input", failing_second_inject)
    async with connected(tmp_path, monkeypatch) as (host, client):
        bot = await _bot(client)
        other, server_session = host.open()
        await handshake(other, host.token)
        opened, _ = await request(
            other,
            "screen.open",
            {"bot_id": bot["id"], "source": "browser", "mode": "control"},
        )
        session_id = ok(opened)["session_id"]
        await screen_service.send_input(
            server_session,
            session_id=session_id,
            event={"t": "down", "x": 0.25, "y": 0.25, "button": 0},
        )
        assert "0" in control._held[session_id]
        with pytest.raises(ProtocolError) as caught:
            await screen_service.send_input(
                server_session,
                session_id=session_id,
                event={"t": "down", "x": 0.75, "y": 0.75, "button": 0},
            )
        assert caught.value.code == "input_failed"
        assert "0" in control._held[session_id]
        closed, _ = await request(other, "screen.close", {"session_id": session_id})
        assert ok(closed)["closed"] is True
        assert [event["t"] for event in events] == ["down", "down", "up"]
        assert events[-1]["button"] == "0"
        assert session_id not in control._held
        assert is_paused(bot["id"]) is False


async def test_cancelled_down_injection_keeps_button_for_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.computer import control
    from sevn.computer import screen as screen_service
    from sevn.computer.control import is_paused
    from support.memory import handshake

    load_modules("sevn.http")
    events: list[dict[str, object]] = []
    started = asyncio.Event()

    async def blocking_inject(
        _bot_id: str,
        _source: str,
        event: dict[str, object],
        _width: int,
        _height: int,
    ) -> None:
        events.append(dict(event))
        if event["t"] == "down":
            started.set()
            await asyncio.Event().wait()

    monkeypatch.setattr(control, "inject_input", blocking_inject)
    async with connected(tmp_path, monkeypatch) as (host, client):
        bot = await _bot(client)
        other, server_session = host.open()
        await handshake(other, host.token)
        opened, _ = await request(
            other,
            "screen.open",
            {"bot_id": bot["id"], "source": "browser", "mode": "control"},
        )
        session_id = ok(opened)["session_id"]
        task = asyncio.create_task(
            screen_service.send_input(
                server_session,
                session_id=session_id,
                event={"t": "down", "x": 0.5, "y": 0.5, "button": 0},
            )
        )
        await asyncio.wait_for(started.wait(), timeout=2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert "0" in control._held[session_id]
        closed, _ = await request(other, "screen.close", {"session_id": session_id})
        assert ok(closed)["closed"] is True
        assert [event["t"] for event in events] == ["down", "up"]
        assert session_id not in control._held
        assert is_paused(bot["id"]) is False


async def test_finish_continues_video_detach_and_audit_when_indicator_hide_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.computer import indicator
    from sevn.computer import screen as screen_service

    load_modules("sevn.http")
    calls: list[bool] = []

    class StubLink:
        enabled = True

        async def screen_attach(self, _session: object, attach: bool) -> None:
            calls.append(attach)

    monkeypatch.setattr("sevn.transports.link.active", lambda: StubLink())
    monkeypatch.setattr(screen_service, "host_platform", lambda: "darwin")
    monkeypatch.setattr(screen_service, "screen_recording_allowed", lambda: True)
    monkeypatch.setattr(screen_service, "accessibility_allowed", lambda: True)
    monkeypatch.setattr(screen_service, "_mac_display_size", lambda: (1280, 720))
    async with connected(tmp_path, monkeypatch) as (_host, client):
        bot = await _bot(client)
        opened, _ = await request(
            client,
            "screen.open",
            {"bot_id": bot["id"], "source": "host", "mode": "view"},
        )
        session_id = ok(opened)["session_id"]
        assert calls == [True]

        async def failing_publish(*_args: object, **_kwargs: object) -> None:
            raise RuntimeError("indicator unavailable")

        monkeypatch.setattr(indicator, "emit_event", failing_publish)
        closed, _ = await request(client, "screen.close", {"session_id": session_id})
        assert ok(closed)["closed"] is True
        assert calls == [True, False]
        with sqlite3.connect(tmp_path / "sevn.db") as db:
            row = db.execute(
                "SELECT ended_at FROM screen_sessions WHERE id = ?", (session_id,)
            ).fetchone()
            audit = [
                json.loads(payload)
                for (payload,) in db.execute("SELECT payload FROM events WHERE type = 'audit'")
            ]
        assert row is not None and row[0] is not None
        assert any(
            item.get("action") == "screen.close" and item.get("session_id") == session_id
            for item in audit
        )


async def test_losing_the_capture_ends_every_view_without_starting_it_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.computer import indicator
    from sevn.computer import screen as screen_service
    from sevn.computer.control import is_paused

    load_modules("sevn.http")
    calls: list[bool] = []

    class StubLink:
        enabled = True

        async def screen_attach(self, _session: object, attach: bool) -> None:
            calls.append(attach)

    monkeypatch.setattr("sevn.transports.link.active", lambda: StubLink())
    monkeypatch.setattr(screen_service, "host_platform", lambda: "darwin")
    monkeypatch.setattr(screen_service, "screen_recording_allowed", lambda: True)
    monkeypatch.setattr(screen_service, "accessibility_allowed", lambda: True)
    monkeypatch.setattr(screen_service, "_mac_display_size", lambda: (1280, 720))
    async with connected(tmp_path, monkeypatch) as (_host, client):
        bots = [await _bot(client), await _bot(client)]
        for bot in bots:
            opened, _ = await request(
                client,
                "screen.open",
                {"bot_id": bot["id"], "source": "host", "mode": "control"},
            )
            ok(opened)
        owner = next(iter(screen_service._sessions.values())).owner
        calls.clear()

        await screen_service.end_video_sessions(owner)

        assert calls == [False], "the capture is released once and never requested again"
        assert screen_service._sessions == {}
        assert not indicator.active()
        assert not any(is_paused(bot["id"]) for bot in bots)
        with sqlite3.connect(tmp_path / "sevn.db") as db:
            rows = db.execute("SELECT ended_at FROM screen_sessions").fetchall()
        assert len(rows) == 2 and all(row[0] is not None for row in rows)


async def test_indicator_event_failure_does_not_fail_screen_actions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.computer import screen as screen_service

    load_modules("sevn.http")
    async with connected(tmp_path, monkeypatch) as (host, client):
        bot = await _bot(client)
        original_emit = host.hub.emit

        async def fail_indicator(type_: str, entity: str, payload: dict[str, object]) -> object:
            if type_ == "screen.session":
                raise RuntimeError("indicator outbox unavailable")
            return await original_emit(type_, entity, payload)

        monkeypatch.setattr(host.hub, "emit", fail_indicator)
        opened, _ = await request(
            client,
            "screen.open",
            {"bot_id": bot["id"], "source": "browser", "mode": "view"},
        )
        session_id = ok(opened)["session_id"]
        closed, _ = await request(client, "screen.close", {"session_id": session_id})
        assert ok(closed)["closed"] is True
        assert screen_service._sessions == {}
        with sqlite3.connect(tmp_path / "sevn.db") as db:
            audit = [
                json.loads(payload)
                for (payload,) in db.execute("SELECT payload FROM events WHERE type = 'audit'")
            ]
        assert any(
            item.get("action") == "screen.close" and item.get("session_id") == session_id
            for item in audit
        )


async def test_close_orphaned_sessions_at_startup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.computer import screen as screen_service

    load_modules("sevn.http")
    async with connected(tmp_path, monkeypatch) as (host, client):
        bot = await _bot(client)
        session_id = mint_id("scr_")
        with sqlite3.connect(tmp_path / "sevn.db") as db:
            db.execute(
                "INSERT INTO screen_sessions (id, bot_id, device_id, source, mode, "
                "started_at, ended_at) VALUES (?, ?, NULL, 'browser', 'view', "
                "'2026-01-01 09:00:00', NULL)",
                (session_id, bot["id"]),
            )
            db.commit()
        closed = await screen_service.close_orphaned_sessions(host.hub)
        assert closed == 1
        with sqlite3.connect(tmp_path / "sevn.db") as db:
            row = db.execute(
                "SELECT ended_at FROM screen_sessions WHERE id = ?", (session_id,)
            ).fetchone()
            events = [
                json.loads(payload)
                for (payload,) in db.execute(
                    "SELECT payload FROM events WHERE type = 'screen.session'"
                )
            ]
        assert row is not None and row[0] is not None
        assert any(
            item.get("session_id") == session_id and item.get("open") is False for item in events
        )


def test_browser_input_mapping_forwards_click_count(monkeypatch: pytest.MonkeyPatch) -> None:
    from sevn.computer import control

    captured: list[dict[str, object]] = []

    async def fake_dispatch(session: object, event: dict[str, object]) -> None:
        captured.append(event)

    async def noop_async(*_args: object, **_kwargs: object) -> None:
        return None

    async def fake_view(*_args: object, **_kwargs: object) -> object:
        return object()

    monkeypatch.setattr("sevn.browser.assist.is_interactive", lambda _bot: True)
    monkeypatch.setattr("sevn.browser.tools.require_browser_enabled", noop_async)
    monkeypatch.setattr("sevn.browser.tools.view_session", fake_view)
    monkeypatch.setattr("sevn.browser.assist.dispatch_input", fake_dispatch)
    asyncio.run(
        control._inject_browser(
            "bot_test",
            {"t": "down", "x": 0.5, "y": 0.5, "button": 0, "click_count": 2},
            100,
            100,
        )
    )
    assert captured == [{"type": "down", "x": 50.0, "y": 50.0, "button": 0, "clickCount": 2}]
    asyncio.run(
        control._inject_browser(
            "bot_test",
            {"t": "move", "x": 1.0, "y": 1.0},
            100,
            100,
        )
    )
    assert captured[-1] == {"type": "move", "x": 99.0, "y": 99.0}


@pytest.mark.skipif(
    not sys.platform.startswith("linux") or not os.environ.get("DISPLAY"),
    reason="requires Linux X11 display",
)
def test_x11_real_libx11_resolves_ascii_and_pastes_url() -> None:
    import ctypes
    import time

    from sevn.computer import control

    x11 = ctypes.CDLL("libX11.so.6")
    x11.XOpenDisplay.restype = ctypes.c_void_p
    x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
    x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
    display = x11.XOpenDisplay(None)
    if not display:
        pytest.skip("cannot open the X11 display")
    try:
        x11.XDefaultRootWindow.restype = ctypes.c_ulong
        x11.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
        root = x11.XDefaultRootWindow(display)
        x11.XCreateSimpleWindow.restype = ctypes.c_ulong
        x11.XCreateSimpleWindow.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_uint,
            ctypes.c_uint,
            ctypes.c_uint,
            ctypes.c_ulong,
            ctypes.c_ulong,
        ]
        window = x11.XCreateSimpleWindow(display, root, 0, 0, 200, 200, 0, 0, 0)
        x11.XSelectInput.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_long]
        x11.XSelectInput(display, window, 1 | 2)
        x11.XMapWindow.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        x11.XMapWindow(display, window)
        x11.XSetInputFocus.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.c_int,
            ctypes.c_ulong,
        ]
        x11.XSetInputFocus(display, window, 2, 0)
        x11.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
        x11.XSync(display, 0)
        x11.XKeysymToKeycode.restype = ctypes.c_ubyte
        x11.XKeysymToKeycode.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        keymap = control._x11_keymap(control._x11_libraries()[0], display)
        missing = [chr(code) for code in range(0x20, 0x7F) if chr(code) not in keymap]
        assert missing == []
        x11.XPending.restype = ctypes.c_int
        x11.XPending.argtypes = [ctypes.c_void_p]
        x11.XNextEvent.restype = ctypes.c_int
        x11.XNextEvent.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        x11.XLookupString.restype = ctypes.c_int
        x11.XLookupString.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.POINTER(ctypes.c_ulong),
            ctypes.c_void_p,
        ]
        x11.XFlush.argtypes = [ctypes.c_void_p]
        event = (ctypes.c_long * 24)()

        def drain() -> list[str]:
            chars: list[str] = []
            while x11.XPending(display) > 0:
                x11.XNextEvent(display, ctypes.byref(event))
                kind = ctypes.cast(ctypes.addressof(event), ctypes.POINTER(ctypes.c_int))[0]
                if kind != 2:
                    continue
                buffer = ctypes.create_string_buffer(32)
                keysym = ctypes.c_ulong()
                count = x11.XLookupString(
                    ctypes.byref(event),
                    ctypes.cast(buffer, ctypes.c_void_p),
                    len(buffer),
                    ctypes.byref(keysym),
                    None,
                )
                if count > 0:
                    chars.append(buffer.raw[:count].decode("utf-8"))
            return chars

        while x11.XPending(display) > 0:
            x11.XNextEvent(display, ctypes.byref(event))
        url = "https://a.b/c?d=1&a_b~"
        control._inject_x11({"t": "paste", "text": url}, 0.5, 0.5, 100, 100)
        received = ""
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and received != url:
            x11.XSync(display, 0)
            received += "".join(drain())
            if received != url:
                time.sleep(0.01)
        assert received == url
    finally:
        x11.XCloseDisplay(display)


async def test_restricted_profile_reports_and_refuses_screen_control(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.computer import screen as screen_service
    from sevn.control import native

    load_modules("sevn.http")
    state = {"restricted": True}

    async def is_restricted() -> bool:
        return state["restricted"]

    monkeypatch.setattr(native, "restricted_host", is_restricted)
    monkeypatch.setattr(screen_service, "host_platform", lambda: "darwin")
    monkeypatch.setattr(screen_service, "screen_recording_allowed", lambda: True)
    monkeypatch.setattr(screen_service, "accessibility_allowed", lambda: True)
    fake_jpeg = {
        "mime": "image/jpeg",
        "data": base64.b64encode(b"\xff\xd8\xff\xd9").decode("ascii"),
        "width": 2,
        "height": 2,
    }

    async def fake_capture(*_args: object) -> dict[str, object]:
        return fake_jpeg

    monkeypatch.setattr(screen_service, "_capture_source_jpeg", fake_capture)
    monkeypatch.setattr(screen_service, "_mac_display_size", lambda: (1280, 720))

    async def attached(_owner: object, _attach: bool) -> None:
        """The view has its video link."""

    monkeypatch.setattr(screen_service, "_link_screen_attach", attached)
    async with connected(tmp_path, monkeypatch) as (_host, client):
        bot = await _bot(client)
        listed, _ = await request(client, "screen.sources", {"bot_id": bot["id"]})
        sources = {item["source"]: item for item in ok(listed)["sources"]}
        assert sources["host"]["available"] is True
        assert sources["host"]["control"] is False
        assert "restricted" in (sources["host"]["reason"] or "")
        # The bot browser itself is off there, so its view must not be offered.
        assert sources["browser"]["available"] is False
        assert sources["browser"]["control"] is False
        assert "restricted" in (sources["browser"]["reason"] or "")

        for method, params, code in (
            ("screen.open", {"source": "host", "mode": "control"}, "control_unavailable"),
            ("screen.open", {"source": "browser", "mode": "control"}, "not_available"),
            ("screen.open", {"source": "browser", "mode": "view"}, "not_available"),
            ("screen.snapshot", {"source": "browser"}, "not_available"),
        ):
            denied, _ = await request(client, method, {"bot_id": bot["id"], **params})
            body = error_body(denied)
            assert body["code"] == code
            assert "restricted" in body["message"]

        snapshot, _ = await request(
            client, "screen.snapshot", {"bot_id": bot["id"], "source": "host"}
        )
        assert ok(snapshot)["mime"] == "image/jpeg"

        viewed, _ = await request(
            client,
            "screen.open",
            {"bot_id": bot["id"], "source": "host", "mode": "view"},
        )
        session_id = ok(viewed)["session_id"]
        turned_on, _ = await request(
            client, "screen.control", {"session_id": session_id, "on": True}
        )
        assert error_body(turned_on)["code"] == "control_unavailable"
        sent, _ = await request(
            client,
            "screen.input",
            {
                "session_id": session_id,
                "event": {"t": "move", "x": 0.5, "y": 0.5},
            },
        )
        assert error_body(sent)["code"] == "control_unavailable"
        await request(client, "screen.close", {"session_id": session_id})


async def test_restricted_profile_mid_session_refuses_input_but_releases_control(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.computer import control
    from sevn.computer.control import is_paused
    from sevn.control import native

    load_modules("sevn.http")
    state = {"restricted": False}
    injected: list[dict[str, object]] = []

    async def is_restricted() -> bool:
        return state["restricted"]

    async def fake_inject(
        _bot_id: str,
        _source: str,
        event: dict[str, object],
        _width: int,
        _height: int,
    ) -> None:
        injected.append(dict(event))

    monkeypatch.setattr(native, "restricted_host", is_restricted)
    monkeypatch.setattr(control, "inject_input", fake_inject)
    async with connected(tmp_path, monkeypatch) as (_host, client):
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
            {
                "session_id": session_id,
                "event": {"t": "down", "x": 0.5, "y": 0.5, "button": 0},
            },
        )
        assert injected[-1]["t"] == "down"
        state["restricted"] = True
        blocked, _ = await request(
            client,
            "screen.input",
            {
                "session_id": session_id,
                "event": {"t": "move", "x": 0.6, "y": 0.6},
            },
        )
        assert error_body(blocked)["code"] == "control_unavailable"
        assert [event["t"] for event in injected] == ["down"]

        released, _ = await request(
            client, "screen.control", {"session_id": session_id, "on": False}
        )
        assert ok(released) == {"ok": True, "control": False, "paused": False}
        assert [event["t"] for event in injected] == ["down", "up"]
        assert is_paused(bot["id"]) is False
        closed, _ = await request(client, "screen.close", {"session_id": session_id})
        assert ok(closed)["closed"] is True


async def test_control_on_aborts_when_session_closes_during_restricted_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.computer import screen as screen_service
    from sevn.computer.control import is_paused
    from sevn.contracts.errors import ProtocolError
    from sevn.control import native
    from support.memory import handshake

    load_modules("sevn.http")
    async with connected(tmp_path, monkeypatch) as (host, client):
        bot = await _bot(client)
        other, server_session = host.open()
        await handshake(other, host.token)
        opened, _ = await request(
            other,
            "screen.open",
            {"bot_id": bot["id"], "source": "browser", "mode": "view"},
        )
        session_id = ok(opened)["session_id"]

        async def close_during_restricted() -> bool:
            await server_session.close(1000, "client closed")
            return False

        monkeypatch.setattr(native, "restricted_host", close_during_restricted)
        with pytest.raises(ProtocolError) as caught:
            await screen_service.control_session(server_session, session_id=session_id, on=True)
        assert caught.value.code == "not_found"
        assert is_paused(bot["id"]) is False
        assert screen_service._sessions.get(session_id) is None
        with sqlite3.connect(tmp_path / "sevn.db") as db:
            row = db.execute(
                "SELECT ended_at FROM screen_sessions WHERE id = ?", (session_id,)
            ).fetchone()
        assert row is not None and row[0] is not None


async def test_control_on_aborts_when_session_closes_during_dimension_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.computer import screen as screen_service
    from sevn.computer.control import is_paused

    load_modules("sevn.http")
    async with connected(tmp_path, monkeypatch) as (_host, client):
        bot = await _bot(client)
        opened, _ = await request(
            client,
            "screen.open",
            {"bot_id": bot["id"], "source": "browser", "mode": "view"},
        )
        session_id = ok(opened)["session_id"]
        original = screen_service._refresh_live_dimensions
        first = True

        async def close_mid_refresh(live: Any) -> tuple[int, int]:
            nonlocal first
            if first:
                first = False
                await original(live)
                await screen_service._finish(live.session_id, reason="closed")
                return live.width, live.height
            return await original(live)

        monkeypatch.setattr(screen_service, "_refresh_live_dimensions", close_mid_refresh)
        response, _ = await request(
            client, "screen.control", {"session_id": session_id, "on": True}
        )
        assert error_body(response)["code"] == "not_found"
        assert is_paused(bot["id"]) is False
        assert screen_service._sessions.get(session_id) is None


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


async def test_snapshot_returns_typed_errors_instead_of_placeholder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.computer import screen as screen_service

    load_modules("sevn.http")
    async with connected(tmp_path, monkeypatch) as (_, client):
        bot = await _bot(client)
        monkeypatch.setenv("SEVN_SCREEN__ENABLED", "false")
        for platform, screen in (("linux", "desktop"), ("darwin", "host")):
            monkeypatch.setattr(screen_service, "host_platform", lambda value=platform: value)
            disabled, _ = await request(
                client, "screen.snapshot", {"bot_id": bot["id"], "source": screen}
            )
            disabled_error = error_body(disabled)
            assert disabled_error["code"] == "not_available"
            assert "turned off" in disabled_error["message"]
        # The bot browser is not a screen capture, so its preview keeps working.
        jpeg: dict[str, object] = {"mime": "image/jpeg", "data": "", "width": 2, "height": 2}

        async def browser_jpeg(_bot_id: str) -> dict[str, object]:
            return jpeg

        monkeypatch.setattr(screen_service, "_capture_browser_jpeg", browser_jpeg)
        listed, _ = await request(client, "screen.sources", {"bot_id": bot["id"]})
        offered = {item["source"]: item["available"] for item in ok(listed)["sources"]}
        assert offered["browser"] is True
        browser, _ = await request(
            client, "screen.snapshot", {"bot_id": bot["id"], "source": "browser"}
        )
        assert ok(browser) == jpeg

        monkeypatch.setenv("SEVN_SCREEN__ENABLED", "true")
        monkeypatch.setattr(screen_service, "host_platform", lambda: "darwin")
        monkeypatch.setattr(screen_service, "screen_recording_allowed", lambda: False)
        denied, _ = await request(
            client, "screen.snapshot", {"bot_id": bot["id"], "source": "host"}
        )
        denied_error = error_body(denied)
        assert denied_error["code"] == "needs_permission"
        assert "Screen Recording permission" in denied_error["message"]

        monkeypatch.setattr(screen_service, "screen_recording_allowed", lambda: True)
        monkeypatch.setattr(screen_service, "accessibility_allowed", lambda: True)

        async def failed_capture(*_args: object) -> None:
            return None

        monkeypatch.setattr(screen_service, "_capture_source_jpeg", failed_capture)
        failed, _ = await request(
            client, "screen.snapshot", {"bot_id": bot["id"], "source": "host"}
        )
        failed_error = error_body(failed)
        assert failed_error["code"] == "not_available"
        assert failed_error["message"] == "could not capture the host screen"


async def test_snapshot_sidecar_failure_reports_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.computer import screen as screen_service
    from sevn.transports import link as link_transport

    load_modules("sevn.http")
    script = tmp_path / "fake-link"
    script.write_text(
        "#!/bin/sh\necho 'sevn-link selftest: the display is asleep' >&2\nexit 1\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    monkeypatch.setattr(screen_service, "host_platform", lambda: "darwin")
    monkeypatch.setattr(screen_service, "screen_recording_allowed", lambda: True)
    monkeypatch.setattr(screen_service, "accessibility_allowed", lambda: True)
    monkeypatch.setattr(link_transport, "binary_path", lambda _settings: str(script))
    async with connected(tmp_path / "home", monkeypatch) as (_, client):
        bot = await _bot(client)
        sidecar, _ = await request(
            client, "screen.snapshot", {"bot_id": bot["id"], "source": "host"}
        )
        sidecar_error = error_body(sidecar)
        assert sidecar_error["code"] == "not_available"
        assert sidecar_error["message"] == "the display is asleep"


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
                risky_failed, risky = await asyncio.wait_for(
                    bridge.call("kill_app", {"pid": 502}), timeout=5
                )
                assert risky_failed is True
                assert risky["error"] == "paused_by_user"
            assert host.cards() == [], "paused risky calls must not show an approval card"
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
    from sevn.computer.control import PAUSED_MESSAGE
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
            fake = await claude_turn(
                host,
                [
                    computer_call("list_windows", {}),
                    computer_call("kill_app", {"pid": 502}),
                ],
            )
            assert len(fake.tool_results) == 2
            for result in fake.tool_results:
                assert result["is_error"]
                assert result["text"] == PAUSED_MESSAGE
            assert host.cards() == [], "paused risky calls must not show an approval card"
            assert driver.tool_calls() == []
    finally:
        driver.cleanup()


def test_claude_sdk_hook_surfaces_paused_reason_as_denial_message() -> None:
    from claude_agent_sdk import PermissionResultDeny, ToolPermissionContext
    from sevn.computer.control import PAUSED_MESSAGE
    from sevn.runtime.runtimes.claude import _Refusal, _sdk_hook

    async def ask(_tool: str, _args: object, _request_id: str) -> _Refusal:
        return _Refusal(PAUSED_MESSAGE)

    denied = asyncio.run(
        _sdk_hook(ask)(
            "mcp__cua-driver__list_windows",
            {},
            ToolPermissionContext(tool_use_id="toolu_paused"),
        )
    )
    assert isinstance(denied, PermissionResultDeny)
    assert denied.message == PAUSED_MESSAGE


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
    assert ours == "0022_screen_sessions"
    assert script_head()
    assert down_revision_of(ours) == "0021_push_registrations"


def test_upgrade_from_push_registrations_head_applies_screen_sessions(tmp_path: Path) -> None:
    from alembic import command
    from sevn.store.db import _alembic_config

    path = tmp_path / "previous.db"
    config = _alembic_config()
    config.set_main_option("sqlalchemy.url", f"sqlite:///{path}")
    command.upgrade(config, "0021_push_registrations")
    stamp = "2026-01-01 09:00:00"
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
        db.execute(
            """
            INSERT INTO devices (id, name, platform, pubkey_ed25519, pubkey_x25519, scope,
                created_at, last_seen, revoked_at, caps)
            VALUES ('dev_fixture', 'Fixture phone', 'web', 'pk', NULL, 'member', ?,
                NULL, NULL, NULL)
            """,
            (stamp,),
        )
        db.execute(
            """
            INSERT INTO push_registrations (id, device_id, pubkey_x25519, token, platform,
                created_at, updated_at)
            VALUES ('push_fixture', 'dev_fixture', NULL, NULL, 'web', ?, ?)
            """,
            (stamp, stamp),
        )
        db.commit()
    command.upgrade(config, "head")
    with sqlite3.connect(path) as db:
        kept = db.execute("SELECT id FROM bots").fetchall()
        push = db.execute("SELECT id, device_id FROM push_registrations").fetchall()
        tables = {name for (name,) in db.execute("SELECT name FROM sqlite_master")}
        columns = {item[1] for item in db.execute("PRAGMA table_info(screen_sessions)")}
    assert kept == [("bot_fixture",)]
    assert push == [("push_fixture", "dev_fixture")]
    assert "push_registrations" in tables
    assert "screen_sessions" in tables
    assert {"id", "bot_id", "device_id", "source", "mode", "started_at", "ended_at"} <= columns
    command.downgrade(config, "0021_push_registrations")
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT id FROM bots").fetchall() == [("bot_fixture",)]
        assert db.execute("SELECT id FROM push_registrations").fetchall() == [("push_fixture",)]
        tables = {name for (name,) in db.execute("SELECT name FROM sqlite_master")}
    assert "screen_sessions" not in tables
    assert "push_registrations" in tables


def test_input_contract_accepts_drag_button_and_dom_ids() -> None:
    from sevn.computer.control import validate_event
    from sevn.computer.errors import ComputerError

    drag = validate_event({"t": "move", "x": 0.25, "y": 0.75, "button": 2})
    assert drag == {"t": "move", "x": 0.25, "y": 0.75, "button": 2}
    plain = validate_event({"t": "move", "x": 0.25, "y": 0.75})
    assert plain == {"t": "move", "x": 0.25, "y": 0.75}
    for raw, expected in ((0, 0), (3, 3), (4, 4), ("back", "back"), ("forward", "forward")):
        event = validate_event({"t": "down", "x": 0.25, "y": 0.75, "button": raw})
        assert event["button"] == expected
        assert event["click_count"] == 1
    assert (
        validate_event({"t": "up", "x": 0.25, "y": 0.75, "button": 0, "click_count": 3})[
            "click_count"
        ]
        == 3
    )
    for invalid in (True, -1, 5, "side", "9"):
        with pytest.raises(ComputerError):
            validate_event({"t": "move", "x": 0.25, "y": 0.75, "button": invalid})
    for invalid in (0, 4, -1, True, "2", 2.0):
        with pytest.raises(ComputerError):
            validate_event({"t": "down", "x": 0.25, "y": 0.75, "button": 0, "click_count": invalid})


@pytest.mark.parametrize("modern", [True, False])
def test_mac_wheel_follows_dom_direction(monkeypatch: pytest.MonkeyPatch, modern: bool) -> None:
    from sevn.computer import control

    wheels: list[tuple[int, ...]] = []

    class Fn:
        def __init__(self, fn: Any = None) -> None:
            self.restype: object = None
            self.argtypes: object = None
            self._fn = fn

        def __call__(self, *args: object) -> object:
            return self._fn(*args) if self._fn is not None else None

    def wheel_event(*args: Any) -> object:
        wheels.append(tuple(int(value) for value in args[3:]))
        return 1

    class FakeCG:
        def __init__(self) -> None:
            self.CGEventCreateMouseEvent = Fn()
            self.CGEventCreateKeyboardEvent = Fn()
            self.CGEventSetFlags = Fn()
            self.CGEventSetIntegerValueField = Fn()
            self.CGEventKeyboardSetUnicodeString = Fn()
            self.CGEventPost = Fn()
            self.CFRelease = Fn()
            self.CGEventCreateScrollWheelEvent = Fn(wheel_event)
            if modern:
                self.CGEventCreateScrollWheelEvent2 = Fn(wheel_event)

    monkeypatch.setattr(control.ctypes, "CDLL", lambda _path: FakeCG())
    # DOM: positive is down/right. CGEvent: positive is up/left.
    control._inject_macos(
        {"t": "wheel", "x": 0.5, "y": 0.5, "dx": 30.0, "dy": 120.0}, 0.5, 0.5, 100, 100
    )
    control._inject_macos(
        {"t": "wheel", "x": 0.5, "y": 0.5, "dx": -30.0, "dy": -120.0}, 0.5, 0.5, 100, 100
    )
    assert wheels == ([(-120, -30, 0), (120, 30, 0)] if modern else [(-120,), (120,)])


def test_mac_injection_maps_drags_buttons_and_forward_delete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sevn.computer import control

    mouse_events: list[tuple[int, int]] = []
    click_states: list[tuple[int, int]] = []
    key_events: list[tuple[int, bool]] = []

    class Fn:
        def __init__(self, fn: Any = None) -> None:
            self.restype: object = None
            self.argtypes: object = None
            self._fn = fn

        def __call__(self, *args: object) -> object:
            return self._fn(*args) if self._fn is not None else None

    def mouse_event(*args: object) -> object:
        mouse_events.append((int(args[1]), int(args[3])))
        return 1

    def key_event(*args: object) -> object:
        key_events.append((int(args[1]), bool(args[2])))
        return 2

    def set_click_state(*args: object) -> object:
        click_states.append((int(args[1]), int(args[2])))
        return None

    class FakeCG:
        CGEventCreateMouseEvent = Fn(mouse_event)
        CGEventPost = Fn()
        CGEventCreateKeyboardEvent = Fn(key_event)
        CGEventSetFlags = Fn()
        CGEventSetIntegerValueField = Fn(set_click_state)
        CGEventKeyboardSetUnicodeString = Fn()
        CFRelease = Fn()

    monkeypatch.setattr(control.ctypes, "CDLL", lambda _path: FakeCG())
    for event, phase, button in (
        ({"t": "move", "x": 0.2, "y": 0.3, "button": 2}, 7, 1),
        ({"t": "move", "x": 0.2, "y": 0.3, "button": 1}, 27, 2),
        ({"t": "move", "x": 0.2, "y": 0.3}, 5, 0),
        ({"t": "down", "x": 0.2, "y": 0.3, "button": 2}, 3, 1),
        ({"t": "up", "x": 0.2, "y": 0.3, "button": 2}, 4, 1),
        ({"t": "down", "x": 0.2, "y": 0.3, "button": 1}, 25, 2),
        ({"t": "up", "x": 0.2, "y": 0.3, "button": 1}, 26, 2),
        ({"t": "move", "x": 0.2, "y": 0.3, "button": 3}, 27, 3),
        ({"t": "down", "x": 0.2, "y": 0.3, "button": 4}, 25, 4),
        ({"t": "up", "x": 0.2, "y": 0.3, "button": 3}, 26, 3),
    ):
        control._inject_macos(event, 0.2, 0.3, 100, 100)
        assert mouse_events[-1] == (phase, button), event
    for raw_button, phase, button in (("2", 4, 1), ("1", 26, 2)):
        control._inject_macos(
            {"t": "up", "x": 0.2, "y": 0.3, "button": raw_button}, 0.2, 0.3, 100, 100
        )
        assert mouse_events[-1] == (phase, button), raw_button
    click_states.clear()
    control._inject_macos(
        {"t": "down", "x": 0.2, "y": 0.3, "button": 0, "click_count": 2},
        0.2,
        0.3,
        100,
        100,
    )
    assert click_states == [(1, 2)]
    control._inject_macos(
        {"t": "up", "x": 0.2, "y": 0.3, "button": 0, "click_count": 2},
        0.2,
        0.3,
        100,
        100,
    )
    assert click_states == [(1, 2), (1, 2)]
    for key, keycode in (("Delete", 117), ("Backspace", 51)):
        control._inject_macos({"t": "key", "key": key}, 0.0, 0.0, 100, 100)
        assert key_events[-2:] == [(keycode, True), (keycode, False)], key
    sent = len(key_events)
    for key in ("Shift", "Control", "Alt", "Meta"):
        control._inject_macos({"t": "key", "key": key, "mods": [key.lower()]}, 0.0, 0.0, 100, 100)
    assert len(key_events) == sent, "pure modifier taps are no-ops on macOS"


_SHIFT = 1 << 17
_COMMAND = 1 << 20


@pytest.mark.parametrize(
    ("event", "layout", "expected"),
    [
        ({"key": "a"}, "french", (12, 0, "a")),
        ({"key": "A", "mods": ["shift"]}, "french", (12, _SHIFT, "A")),
        ({"key": "7", "mods": []}, "french", (26, _SHIFT, "7")),
        ({"key": "é", "mods": []}, "french", (19, 0, "é")),
        ({"key": "/", "mods": ["shift"]}, "us", (44, 0, "/")),
        ({"key": "ж"}, "us", (0, 0, "ж")),
        ({"key": "a", "mods": ["meta"]}, "french", (12, _COMMAND, None)),
        ({"key": "q", "mods": ["meta"]}, "french", (0, _COMMAND, None)),
        ({"key": "A", "mods": ["meta"]}, "french", (12, _COMMAND, None)),
        ({"key": "z", "mods": ["meta", "shift"]}, "french", (13, _COMMAND | _SHIFT, None)),
        ({"key": "c", "mods": ["meta"]}, "russian", (8, _COMMAND, None)),
        ({"key": "a", "mods": ["meta"]}, "unknown", (0, _COMMAND, None)),
        ({"key": "Enter", "mods": ["shift"]}, "french", (36, _SHIFT, None)),
    ],
)
def test_mac_keys_follow_the_host_layout(
    monkeypatch: pytest.MonkeyPatch,
    event: dict[str, object],
    layout: str,
    expected: tuple[int, int, str | None],
) -> None:
    from unittest.mock import MagicMock

    from sevn.computer import control
    from sevn.computer.mac_layout import MacKey

    layouts = {
        "french": {
            "a": MacKey(12, False),
            "A": MacKey(12, True),
            "q": MacKey(0, False),
            "z": MacKey(13, False),
            "é": MacKey(19, False),
            "7": MacKey(26, True),
        },
        "us": {"/": MacKey(44, False), "?": MacKey(44, True)},
        "russian": {"\u0441": MacKey(8, False)},
        "unknown": {},
    }
    cg = MagicMock()
    cg.CGEventCreateKeyboardEvent.side_effect = lambda _source, code, down: (code, down)
    monkeypatch.setattr(control.ctypes, "CDLL", lambda _path: cg)
    control._inject_macos({"t": "key", **event}, 0.0, 0.0, 100, 100, layouts[layout])

    code, flags, text = expected
    assert [call.args[1] for call in cg.CGEventPost.call_args_list] == [(code, True), (code, False)]
    assert {call.args[1] for call in cg.CGEventSetFlags.call_args_list} == (
        {flags} if flags or text is None else set()
    )
    typed = {
        bytes(call.args[2]).decode("utf-16-le")
        for call in cg.CGEventKeyboardSetUnicodeString.call_args_list
    }
    assert typed == (set() if text is None else {text})


async def test_mac_shortcuts_follow_a_layout_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import MagicMock

    from sevn.computer import control, mac_layout

    now = [100.0]
    active = [{"a": mac_layout.MacKey(0, False)}]
    cg = MagicMock()

    async def read() -> mac_layout.Layout:
        return active[0]

    monkeypatch.setattr(control.sys, "platform", "darwin")
    monkeypatch.setattr(control.ctypes, "CDLL", lambda _path: cg)
    monkeypatch.setattr(mac_layout, "_cached", None)
    monkeypatch.setattr(mac_layout, "time", SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(mac_layout, "_read_in_process", read)

    async def pressed(event: dict[str, object]) -> int:
        await control.inject_input("bot", "host", {"t": "key", "key": "a", **event}, 100, 100)
        return cg.CGEventCreateKeyboardEvent.call_args.args[1]

    assert await pressed({}) == 0
    active[0] = {"a": mac_layout.MacKey(12, False)}
    now[0] += 1
    assert await pressed({"mods": ["meta"]}) == 12, "Cmd+A right after switching to French"


async def test_mac_layout_is_cached_briefly_and_optional(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from sevn.computer import mac_layout

    now = [100.0]
    helper = tmp_path / "helper.py"
    ran = tmp_path / "ran"
    monkeypatch.setenv("SEVN_TEST_PRIVATE", "private")
    monkeypatch.setattr(mac_layout, "_cached", None)
    monkeypatch.setattr(mac_layout, "__file__", str(helper))
    monkeypatch.setattr(mac_layout, "_TIMEOUT_SECONDS", 5.0)
    monkeypatch.setattr(mac_layout.sys, "platform", "darwin")
    monkeypatch.setattr(mac_layout, "time", SimpleNamespace(monotonic=lambda: now[0]))
    helper.write_text(
        f"import os\nopen({str(ran)!r}, 'a').write('x')\n"
        "assert 'SEVN_TEST_PRIVATE' not in os.environ\n"
        "print('{\"a\": [12, false]}')\n",
        encoding="utf-8",
    )
    for _ in range(2):
        assert await mac_layout.active_layout(5) == {"a": (12, False)}
    assert ran.read_text(encoding="utf-8") == "x", "the second lookup is cached"

    helper.write_text("print('not json')", encoding="utf-8")
    now[0] += 6
    assert await mac_layout.active_layout(5) == {}

    helper.write_text("import time\ntime.sleep(60)", encoding="utf-8")
    monkeypatch.setattr(mac_layout, "_TIMEOUT_SECONDS", 0.2)
    now[0] += 6
    assert await mac_layout.active_layout(5) == {}


@pytest.mark.skipif(sys.platform != "darwin", reason="reads macOS keyboard layouts")
async def test_mac_layout_reads_real_layouts(monkeypatch: pytest.MonkeyPatch) -> None:
    from sevn.computer import mac_layout

    french = mac_layout.read_layout("com.apple.keylayout.French")
    assert (french["a"], french["q"], french["1"]) == ((12, False), (0, False), (18, True))
    assert "^" not in french, "a dead key types nothing by itself"
    assert mac_layout.read_layout("com.apple.keylayout.US")["a"] == (0, False)
    assert mac_layout.read_layout("com.apple.keylayout.none") == {}
    monkeypatch.setattr(mac_layout, "_cached", None)
    assert await mac_layout.active_layout(0) == mac_layout.read_layout(), (
        "read by a separate process"
    )


def test_x11_injection_maps_drags_buttons_and_forward_delete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sevn.computer import control

    buttons: list[tuple[int, int]] = []
    motions: list[tuple[int, int]] = []
    key_events: list[tuple[int, int]] = []

    class Fn:
        def __init__(self, fn: Any = None) -> None:
            self.restype: object = None
            self.argtypes: object = None
            self._fn = fn

        def __call__(self, *args: object) -> object:
            return self._fn(*args) if self._fn is not None else None

    keysyms = {b"Delete": 0xFFFF, b"BackSpace": 0x08, b"Control_L": 0xE0}

    class FakeX11:
        def __init__(self) -> None:
            self.XOpenDisplay = Fn(lambda *_args: 1)
            self.XCloseDisplay = Fn()
            self.XStringToKeysym = Fn(lambda name: keysyms.get(name, 0))
            self.XKeysymToKeycode = Fn(lambda _display, sym: int(sym) & 0xFF)
            self.XFlush = Fn()

    class FakeXtst:
        def __init__(self) -> None:
            self.XTestFakeMotionEvent = Fn(
                lambda _d, _s, x, y, _delay: motions.append((int(x), int(y)))
            )
            self.XTestFakeButtonEvent = Fn(
                lambda _d, button, press, _delay: buttons.append((int(button), int(press)))
            )
            self.XTestFakeKeyEvent = Fn(
                lambda _d, code, press, _delay: key_events.append((int(code), int(press)))
            )

    x11 = FakeX11()
    _install_keymap(x11, {})
    xtst = FakeXtst()
    monkeypatch.setattr(
        control.ctypes,
        "CDLL",
        lambda name: x11 if name == "libX11.so.6" else xtst,
    )
    control._inject_x11({"t": "move", "x": 0.5, "y": 0.5, "button": 2}, 0.5, 0.5, 100, 100)
    assert motions[-1] == (50, 50)
    assert buttons == []
    control._inject_x11({"t": "down", "x": 0.5, "y": 0.5, "button": 2}, 0.5, 0.5, 100, 100)
    control._inject_x11({"t": "up", "x": 0.5, "y": 0.5, "button": 2}, 0.5, 0.5, 100, 100)
    assert buttons[-2:] == [(3, 1), (3, 0)], "DOM right button maps to X11 button 3"
    control._inject_x11({"t": "down", "x": 0.5, "y": 0.5, "button": 1}, 0.5, 0.5, 100, 100)
    control._inject_x11({"t": "up", "x": 0.5, "y": 0.5, "button": 1}, 0.5, 0.5, 100, 100)
    assert buttons[-2:] == [(2, 1), (2, 0)], "DOM middle button maps to X11 button 2"
    control._inject_x11({"t": "up", "x": 0.5, "y": 0.5, "button": "2"}, 0.5, 0.5, 100, 100)
    assert buttons[-1] == (3, 0), "canonical held-button string releases right"
    control._inject_x11({"t": "up", "x": 0.5, "y": 0.5, "button": "1"}, 0.5, 0.5, 100, 100)
    assert buttons[-1] == (2, 0), "canonical held-button string releases middle"
    for raw, x11_button in ((3, 8), (4, 9), ("back", 8), ("forward", 9)):
        control._inject_x11({"t": "down", "x": 0.5, "y": 0.5, "button": raw}, 0.5, 0.5, 100, 100)
        control._inject_x11({"t": "up", "x": 0.5, "y": 0.5, "button": raw}, 0.5, 0.5, 100, 100)
        assert buttons[-2:] == [(x11_button, 1), (x11_button, 0)], raw
    control._inject_x11({"t": "key", "key": "Delete"}, 0.0, 0.0, 100, 100)
    assert key_events[-2:] == [(0xFF, 1), (0xFF, 0)]
    control._inject_x11({"t": "key", "key": "Backspace"}, 0.0, 0.0, 100, 100)
    assert key_events[-2:] == [(0x08, 1), (0x08, 0)]
    sent = len(key_events)
    for key in ("Shift", "Control", "Alt", "Meta"):
        control._inject_x11({"t": "key", "key": key, "mods": [key.lower()]}, 0.0, 0.0, 100, 100)
    assert len(key_events) == sent, "pure modifier taps are no-ops on X11"
    control.clear_x11_wheel("")
    buttons.clear()
    control._inject_x11({"t": "wheel", "x": 0.5, "y": 0.5, "dx": 80, "dy": -80}, 0.5, 0.5, 100, 100)
    assert [button for button, press in buttons if press == 1] == [7, 7, 4, 4]
    buttons.clear()
    control._inject_x11({"t": "wheel", "x": 0.5, "y": 0.5, "dx": 20, "dy": 20}, 0.5, 0.5, 100, 100)
    assert buttons == [], "small pixel deltas accumulate before emitting a click"
    control._inject_x11({"t": "wheel", "x": 0.5, "y": 0.5, "dx": 20, "dy": 20}, 0.5, 0.5, 100, 100)
    assert [button for button, press in buttons if press == 1] == [7, 5]


def test_x11_text_and_paste_reject_unmapped_unicode_without_partial_input(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sevn.computer import control
    from sevn.computer.errors import ComputerError

    key_events: list[tuple[int, int]] = []

    class Fn:
        def __init__(self, fn: Any = None) -> None:
            self.restype: object = None
            self.argtypes: object = None
            self._fn = fn

        def __call__(self, *args: object) -> object:
            return self._fn(*args) if self._fn is not None else None

    keysyms = {b"h": 0x68, b"i": 0x69, b"space": 0x20, b"Shift_L": 0xE1}

    class FakeX11:
        def __init__(self) -> None:
            self.XOpenDisplay = Fn(lambda *_args: 1)
            self.XCloseDisplay = Fn()
            self.XStringToKeysym = Fn(lambda name: keysyms.get(name, 0))
            self.XKeysymToKeycode = Fn(
                lambda _display, sym: (
                    int(sym) if 0x20 <= int(sym) <= 0x7E or int(sym) == 0xE1 else 0
                )
            )
            self.XFlush = Fn()

    class FakeXtst:
        def __init__(self) -> None:
            self.XTestFakeMotionEvent = Fn()
            self.XTestFakeButtonEvent = Fn()
            self.XTestFakeKeyEvent = Fn(
                lambda _d, code, press, _delay: key_events.append((int(code), int(press)))
            )

    x11 = FakeX11()
    _install_keymap(x11, _ascii_us_levels())
    xtst = FakeXtst()
    monkeypatch.setattr(
        control.ctypes,
        "CDLL",
        lambda name: x11 if name == "libX11.so.6" else xtst,
    )
    control._inject_x11({"t": "text", "text": "hi"}, 0.0, 0.0, 100, 100)
    assert key_events == [(0x68, 1), (0x68, 0), (0x69, 1), (0x69, 0)]
    key_events.clear()
    url = "https://a.b/c?d=1&a_b~"
    control._inject_x11({"t": "paste", "text": url}, 0.0, 0.0, 100, 100)
    shifted = sum(char in ":?&_~" for char in url)
    assert len(key_events) == 2 * len(url) + 2 * shifted
    for kind, text in (("text", "hi é"), ("paste", "hi 😀")):
        key_events.clear()
        with pytest.raises(ComputerError) as caught:
            control._inject_x11({"t": kind, "text": text}, 0.0, 0.0, 100, 100)
        assert caught.value.code == "unsupported_platform"
        assert key_events == [], "unmapped text must fail before typing any character"


@pytest.mark.parametrize(
    ("char", "expected"),
    [
        ("e", [26]),
        ("€", [_ALTGR_CODE, 26]),
        ("É", [_SHIFT_CODE, 11]),
        ("é", [11]),
        ("7", [_SHIFT_CODE, 16]),
        ("`", [_ALTGR_CODE, 16]),
        ("¿", [_SHIFT_CODE, _ALTGR_CODE, 16]),
        ("Ж", [_SHIFT_CODE, 47]),
        ("ł", [_ALTGR_CODE, 46]),
        ("\n", [36]),
    ],
)
def test_x11_types_each_character_with_the_modifiers_its_layout_needs(
    monkeypatch: pytest.MonkeyPatch, char: str, expected: list[int]
) -> None:
    from sevn.computer import control

    levels = {
        11: (0xE9, 0xC9),
        16: (0xE8, ord("7"), ord("`"), 0xBF),
        26: (ord("e"), ord("E"), 0x20AC),
        36: (0xFF0D,),
        46: (ord("l"), ord("L"), 0x1B3),
        47: (0x6D6, 0x6F6),
    }
    events = _type_x11(monkeypatch, levels, {"t": "text", "text": char})
    assert [code for code, press in events if press] == expected
    held = expected[:-1]
    key = expected[-1]
    assert events == [
        *((code, 1) for code in held),
        (key, 1),
        (key, 0),
        *((code, 0) for code in reversed(held)),
    ]
    assert control._held == {}


def test_x11_key_events_follow_the_host_layout_and_keep_shortcuts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    levels = {20: (ord("/"), ord("?")), 28: (ord("t"), ord("T")), 54: (0x6D3, 0x6F3)}

    def pressed(event: dict[str, object], *, locked: int = 0) -> list[int]:
        events = _type_x11(monkeypatch, levels, {"t": "key", **event}, locked=locked)
        assert sorted(code for code, press in events if press) == sorted(
            code for code, press in events if not press
        )
        return [code for code, press in events if press]

    assert pressed({"key": "/", "mods": ["shift"]}) == [20], "Shift+7 on a German keyboard"
    assert pressed({"key": "T", "mods": ["shift"]}) == [_SHIFT_CODE, 28]
    assert pressed({"key": "T", "mods": []}, locked=2) == [28], "Caps Lock is on at the host"
    assert pressed({"key": "T", "mods": ["ctrl", "shift"]}) == [37, _SHIFT_CODE, 28]
    # Caps Lock at the viewer, at the host, or both: Ctrl+T never becomes Ctrl+Shift+T.
    assert pressed({"key": "T", "mods": ["ctrl"]}) == [37, 28]
    assert pressed({"key": "t", "mods": ["ctrl"]}, locked=2) == [37, 28]
    assert pressed({"key": "T", "mods": ["ctrl"]}, locked=2) == [37, 28]
    assert pressed({"key": "?", "mods": ["ctrl"]}) == [37, _SHIFT_CODE, 20]


def _type_x11(
    monkeypatch: pytest.MonkeyPatch,
    levels: dict[int, tuple[int, ...]],
    event: dict[str, object],
    *,
    locked: int = 0,
) -> list[tuple[int, int]]:
    """Inject one event on a fake X11 keyboard and return its (keycode, press) events."""
    from unittest.mock import MagicMock

    from sevn.computer import control

    sent: list[tuple[int, int]] = []
    x11, xtst = MagicMock(), MagicMock()
    x11.XStringToKeysym.side_effect = lambda name: {b"Shift_L": 0xE1, b"Control_L": 0xE3}.get(
        name, 0
    )
    _install_keymap(x11, {**levels, 37: (0xE3,)}, locked=locked)
    xtst.XTestFakeKeyEvent.side_effect = lambda _d, code, press, _t: sent.append((code, press))
    monkeypatch.setattr(control, "_x11_libraries", lambda: (x11, xtst))
    control._inject_x11(event, 0.0, 0.0, 100, 100)
    return sent


def test_x11_wheel_remainder_is_scoped_per_session_and_cleared(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sevn.computer import control

    buttons: list[tuple[int, int]] = []

    class Fn:
        def __init__(self, fn: Any = None) -> None:
            self.restype: object = None
            self.argtypes: object = None
            self._fn = fn

        def __call__(self, *args: object) -> object:
            return self._fn(*args) if self._fn is not None else None

    class FakeX11:
        def __init__(self) -> None:
            self.XOpenDisplay = Fn(lambda *_args: 1)
            self.XCloseDisplay = Fn()
            self.XStringToKeysym = Fn(lambda _name: 0)
            self.XKeysymToKeycode = Fn(lambda _display, sym: int(sym) & 0xFF)
            self.XFlush = Fn()

    class FakeXtst:
        def __init__(self) -> None:
            self.XTestFakeMotionEvent = Fn()
            self.XTestFakeButtonEvent = Fn(
                lambda _d, button, press, _delay: buttons.append((int(button), int(press)))
            )
            self.XTestFakeKeyEvent = Fn()

    x11 = FakeX11()
    _install_keymap(x11, {})
    xtst = FakeXtst()
    monkeypatch.setattr(
        control.ctypes,
        "CDLL",
        lambda name: x11 if name == "libX11.so.6" else xtst,
    )
    control._x11_wheel_remaining.clear()
    try:
        control._inject_x11(
            {"t": "wheel", "x": 0.5, "y": 0.5, "dx": 20, "dy": 0.0},
            0.5,
            0.5,
            100,
            100,
            "scr_a",
        )
        control._inject_x11(
            {"t": "wheel", "x": 0.5, "y": 0.5, "dx": 20, "dy": 0.0},
            0.5,
            0.5,
            100,
            100,
            "scr_b",
        )
        assert buttons == [], "one session's partial delta must not complete another session's"
        control._inject_x11(
            {"t": "wheel", "x": 0.5, "y": 0.5, "dx": 20, "dy": 0.0},
            0.5,
            0.5,
            100,
            100,
            "scr_a",
        )
        assert [button for button, press in buttons if press == 1] == [7]
        asyncio.run(control.release_held("bot_a", "desktop", "scr_a", 100, 100))
        assert "scr_a" not in control._x11_wheel_remaining
        assert "scr_b" in control._x11_wheel_remaining, "release clears only its session"
        buttons.clear()
        control._inject_x11(
            {"t": "wheel", "x": 0.5, "y": 0.5, "dx": 20, "dy": 0.0},
            0.5,
            0.5,
            100,
            100,
            "scr_b",
        )
        assert [button for button, press in buttons if press == 1] == [7]
        asyncio.run(control.release_held("bot_a", "desktop", "scr_b", 100, 100))
        assert "scr_b" not in control._x11_wheel_remaining
        control._x11_wheel_clicks("scr_c", "x", 20)
        control.clear_x11_wheel("scr_c")
        assert control._x11_wheel_remaining == {}
    finally:
        control._x11_wheel_remaining.clear()


async def test_screen_input_scopes_wheel_state_to_its_session_and_clears_on_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.computer import control

    load_modules("sevn.http")
    seen: list[tuple[str, str]] = []

    async def recording_inject(
        bot_id: str, source: str, event: dict[str, object], width: int, height: int
    ) -> None:
        seen.append((str(event["t"]), control._wheel_session.get()))

    monkeypatch.setattr("sevn.computer.control.inject_input", recording_inject)
    control._x11_wheel_remaining.clear()
    try:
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
            for session_id in (first_id, second_id):
                await request(
                    client,
                    "screen.input",
                    {
                        "session_id": session_id,
                        "event": {"t": "wheel", "x": 0.5, "y": 0.5, "dx": 20, "dy": 0},
                    },
                )
            assert seen == [("wheel", first_id), ("wheel", second_id)]
            control._x11_wheel_clicks(first_id, "x", 20)
            control._x11_wheel_clicks(second_id, "x", 20)
            closed, _ = await request(client, "screen.close", {"session_id": first_id})
            assert ok(closed)["closed"] is True
            assert first_id not in control._x11_wheel_remaining
            assert second_id in control._x11_wheel_remaining
            closed, _ = await request(client, "screen.close", {"session_id": second_id})
            assert ok(closed)["closed"] is True
            assert control._x11_wheel_remaining == {}
    finally:
        control._x11_wheel_remaining.clear()


@pytest.mark.parametrize("failure", ["missing", "disabled", "no_connection"])
async def test_open_screen_requires_active_video_transport_and_cleans_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    from sevn.computer import indicator
    from sevn.computer import screen as screen_service
    from sevn.computer.control import is_paused
    from sevn.config import Settings
    from sevn.paths import Paths
    from sevn.transports import link as link_transport

    load_modules("sevn.http")
    monkeypatch.setattr(screen_service, "host_platform", lambda: "darwin")
    monkeypatch.setattr(screen_service, "screen_recording_allowed", lambda: True)
    monkeypatch.setattr(screen_service, "accessibility_allowed", lambda: True)
    monkeypatch.setattr(screen_service, "_mac_display_size", lambda: (1280, 720))
    async with connected(tmp_path, monkeypatch) as (host, client):
        if failure == "missing":
            monkeypatch.setattr(link_transport, "active", lambda: None)
        else:
            supervisor = link_transport.LinkSupervisor(
                paths=Paths.from_env(), hub=host.hub, settings=Settings()
            )
            supervisor.enabled = failure != "disabled"
            monkeypatch.setattr(link_transport, "active", lambda: supervisor)
        bot = await _bot(client)
        resp, _ = await request(
            client,
            "screen.open",
            {"bot_id": bot["id"], "source": "host", "mode": "control"},
        )
        error = error_body(resp)
        assert error["code"] == "not_available"
        if failure == "no_connection":
            assert "sevn-link connection" in error["message"]
        else:
            assert "sevn-link" in error["message"]
        assert screen_service._sessions == {}
        assert is_paused(bot["id"]) is False
        assert not any(item.get("session_id") for item in indicator.active())
        with sqlite3.connect(tmp_path / "sevn.db") as db:
            rows = db.execute("SELECT ended_at FROM screen_sessions").fetchall()
            actions = [
                json.loads(value)
                for (value,) in db.execute("SELECT payload FROM events WHERE type = 'audit'")
            ]
        assert rows and all(row[0] is not None for row in rows)
        assert any(item.get("action") == "screen.close" for item in actions)


@pytest.mark.parametrize(
    ("code", "message"),
    [
        ("needs_permission", "Screen Recording permission is needed to view this Mac"),
        ("not_available", "the display is asleep"),
    ],
)
async def test_open_screen_surfaces_link_capture_start_failure_and_cleans_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: str, message: str
) -> None:
    from sevn.computer import indicator
    from sevn.computer import screen as screen_service
    from sevn.computer.control import is_paused
    from sevn.transports import link as link_transport

    load_modules("sevn.http")
    calls: list[bool] = []

    class RejectLink:
        enabled = True

        async def screen_attach(self, session: object, attach: bool) -> None:
            calls.append(attach)
            if attach:
                raise link_transport.ScreenAttachError(code, message)

    monkeypatch.setattr(link_transport, "active", lambda: RejectLink())
    monkeypatch.setattr(screen_service, "host_platform", lambda: "darwin")
    monkeypatch.setattr(screen_service, "screen_recording_allowed", lambda: True)
    monkeypatch.setattr(screen_service, "accessibility_allowed", lambda: True)
    monkeypatch.setattr(screen_service, "_mac_display_size", lambda: (1280, 720))
    async with connected(tmp_path, monkeypatch) as (_, client):
        bot = await _bot(client)
        resp, _ = await request(
            client,
            "screen.open",
            {"bot_id": bot["id"], "source": "host", "mode": "control"},
        )
        error = error_body(resp)
        assert error["code"] == code
        assert error["message"] == message
        assert calls == [True, False], "a failed open detaches before returning"
        assert screen_service._sessions == {}
        assert is_paused(bot["id"]) is False
        assert not any(item.get("session_id") for item in indicator.active())
        with sqlite3.connect(tmp_path / "sevn.db") as db:
            rows = db.execute("SELECT ended_at FROM screen_sessions").fetchall()
        assert rows and all(row[0] is not None for row in rows)


async def test_snapshot_leaves_a_live_session_and_control_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.computer import screen as screen_service
    from sevn.computer.control import is_paused

    load_modules("sevn.http")
    fake_jpeg = {
        "mime": "image/jpeg",
        "data": base64.b64encode(b"\xff\xd8\xff\xd9").decode("ascii"),
        "width": 2,
        "height": 2,
    }

    async def fake_capture(*_args: object) -> dict[str, object]:
        return fake_jpeg

    monkeypatch.setattr(screen_service, "_capture_source_jpeg", fake_capture)
    async with connected(tmp_path, monkeypatch) as (_, client):
        bot = await _bot(client)
        opened, _ = await request(
            client,
            "screen.open",
            {"bot_id": bot["id"], "source": "browser", "mode": "control"},
        )
        session_id = ok(opened)["session_id"]
        snap, _ = await request(
            client, "screen.snapshot", {"bot_id": bot["id"], "source": "browser"}
        )
        assert ok(snap)["data"] == fake_jpeg["data"]
        assert session_id in screen_service._sessions
        assert screen_service._sessions[session_id].control_on is True
        assert is_paused(bot["id"]) is True
        closed, _ = await request(client, "screen.close", {"session_id": session_id})
        assert ok(closed)["closed"] is True
        assert is_paused(bot["id"]) is False


async def test_close_releases_dragged_right_button_at_last_drag_point(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    load_modules("sevn.http")
    released: list[dict[str, object]] = []

    async def recording_inject(
        bot_id: str, source: str, event: dict[str, object], width: int, height: int
    ) -> None:
        released.append({**event, "_source": source, "_width": width, "_height": height})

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
            {
                "session_id": session_id,
                "event": {"t": "down", "x": 0.1, "y": 0.2, "button": 2},
            },
        )
        await request(
            client,
            "screen.input",
            {
                "session_id": session_id,
                "event": {"t": "move", "x": 0.7, "y": 0.8, "button": 2},
            },
        )
        closed, _ = await request(client, "screen.close", {"session_id": session_id})
        assert ok(closed)["closed"] is True
        ups = [event for event in released if event.get("t") == "up"]
        assert len(ups) == 1, released
        assert ups[0]["button"] == "2", "right button identity survives to release"
        assert ups[0]["x"] == 0.7 and ups[0]["y"] == 0.8, "release uses the last drag point"


@pytest.mark.parametrize("setting", ["test_pattern = true", "enabled = false"])
async def test_a_linux_host_always_calls_its_screen_desktop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, setting: str
) -> None:
    load_modules("sevn.http")
    async with connected(tmp_path, monkeypatch) as (_, client):
        bot = await _bot(client)
        with (tmp_path / "config.toml").open("a") as config:
            config.write(f"\n[screen]\n{setting}\n")
        monkeypatch.setattr("sevn.computer.screen.host_platform", lambda: "linux")
        listed, _ = await request(client, "screen.sources", {"bot_id": bot["id"]})
        sources = {item["source"]: item for item in ok(listed)["sources"]}
        assert set(sources) == {"desktop", "browser"}
        assert sources["desktop"]["available"] is (setting == "test_pattern = true")


async def test_pure_wayland_desktop_is_unavailable_with_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    load_modules("sevn.http")
    async with connected(tmp_path, monkeypatch) as (_, client):
        bot = await _bot(client)
        monkeypatch.setattr("sevn.computer.screen.host_platform", lambda: "linux")
        monkeypatch.delenv("DISPLAY", raising=False)
        monkeypatch.setenv("XDG_SESSION_TYPE", "wayland")
        monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-1")
        listed, _ = await request(client, "screen.sources", {"bot_id": bot["id"]})
        sources = {item["source"]: item for item in ok(listed)["sources"]}
        desktop = sources["desktop"]
        assert desktop["available"] is False
        assert desktop["status"] == "unavailable"
        assert desktop["control"] is False
        assert "portal" in desktop["reason"].lower()


async def test_live_dimensions_refresh_after_browser_viewport_resize(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.computer import screen as screen_service

    load_modules("sevn.http")
    size = [800, 600]
    injected: list[tuple[dict[str, object], int, int]] = []
    viewport_calls = 0

    async def viewport(_bot_id: str) -> tuple[int, int]:
        nonlocal viewport_calls
        viewport_calls += 1
        return size[0], size[1]

    async def recording_inject(
        bot_id: str, source: str, event: dict[str, object], width: int, height: int
    ) -> None:
        injected.append((dict(event), width, height))

    monkeypatch.setattr(screen_service, "_browser_viewport", viewport)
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
            {"session_id": session_id, "event": {"t": "down", "x": 0.5, "y": 0.5, "button": 0}},
        )
        await request(
            client,
            "screen.input",
            {"session_id": session_id, "event": {"t": "move", "x": 0.5, "y": 0.5}},
        )
        assert injected[-1][1:] == (800, 600)
        assert viewport_calls == 1, "events within the cache window reuse the viewport size"
        size[:] = [1280, 800]
        live = screen_service._sessions[session_id]
        live.dimensions_at = 0.0
        await request(
            client,
            "screen.input",
            {"session_id": session_id, "event": {"t": "move", "x": 0.5, "y": 0.5}},
        )
        assert injected[-1][1:] == (1280, 800)
        assert viewport_calls == 2, "expired cache refreshes and sees the size change"
        assert (live.width, live.height) == (1280, 800)
        injected.clear()
        size[:] = [1024, 768]
        live.dimensions_at = 0.0
        await request(client, "screen.close", {"session_id": session_id})
        assert injected and injected[-1][1:] == (1024, 768), "release maps at current size"
        assert viewport_calls == 3


async def test_live_dimensions_refresh_after_macos_display_resize(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.computer import screen as screen_service

    load_modules("sevn.http")
    size = [1440, 900]
    injected: list[tuple[int, int]] = []

    async def recording_inject(
        bot_id: str, source: str, event: dict[str, object], width: int, height: int
    ) -> None:
        injected.append((width, height))

    monkeypatch.setattr(screen_service, "host_platform", lambda: "darwin")
    monkeypatch.setattr(screen_service, "screen_recording_allowed", lambda: True)
    monkeypatch.setattr(screen_service, "accessibility_allowed", lambda: True)
    monkeypatch.setattr(screen_service, "_mac_display_size", lambda: (size[0], size[1]))
    monkeypatch.setattr("sevn.computer.control.inject_input", recording_inject)
    _stub_screen_link(monkeypatch)
    async with connected(tmp_path, monkeypatch) as (_, client):
        bot = await _bot(client)
        opened, _ = await request(
            client,
            "screen.open",
            {"bot_id": bot["id"], "source": "host", "mode": "control"},
        )
        session_id = ok(opened)["session_id"]
        await request(
            client,
            "screen.input",
            {"session_id": session_id, "event": {"t": "move", "x": 0.5, "y": 0.5}},
        )
        assert injected[-1] == (1440, 900)
        size[:] = [1920, 1080]
        screen_service._sessions[session_id].dimensions_at = 0.0
        await request(
            client,
            "screen.input",
            {"session_id": session_id, "event": {"t": "move", "x": 0.5, "y": 0.5}},
        )
        assert injected[-1] == (1920, 1080)
        await request(client, "screen.close", {"session_id": session_id})


async def test_live_dimensions_refresh_after_x11_display_resize(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    from sevn.computer import screen as screen_service

    load_modules("sevn.http")
    size = [1366, 768]
    injected: list[tuple[int, int]] = []
    x11_calls: list[int] = []

    def x11_size() -> tuple[int, int]:
        x11_calls.append(threading.get_ident())
        return size[0], size[1]

    async def recording_inject(
        bot_id: str, source: str, event: dict[str, object], width: int, height: int
    ) -> None:
        injected.append((width, height))

    monkeypatch.setattr(screen_service, "host_platform", lambda: "linux")
    monkeypatch.setenv("DISPLAY", ":99")
    monkeypatch.setenv("XDG_SESSION_TYPE", "x11")
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.setattr(screen_service, "_x11_display_size", x11_size)
    monkeypatch.setattr("sevn.computer.control.inject_input", recording_inject)
    _stub_screen_link(monkeypatch)
    async with connected(tmp_path, monkeypatch) as (_, client):
        bot = await _bot(client)
        opened, _ = await request(
            client,
            "screen.open",
            {"bot_id": bot["id"], "source": "desktop", "mode": "control"},
        )
        session_id = ok(opened)["session_id"]
        await request(
            client,
            "screen.input",
            {"session_id": session_id, "event": {"t": "move", "x": 0.5, "y": 0.5}},
        )
        assert injected[-1] == (1366, 768)
        assert x11_calls and x11_calls[-1] != threading.get_ident(), (
            "X11 display lookup runs off the event loop"
        )
        calls_before_cache = len(x11_calls)
        await request(
            client,
            "screen.input",
            {"session_id": session_id, "event": {"t": "move", "x": 0.5, "y": 0.5}},
        )
        assert len(x11_calls) == calls_before_cache, "cached dimensions skip X11 lookup"
        size[:] = [1280, 1024]
        screen_service._sessions[session_id].dimensions_at = 0.0
        await request(
            client,
            "screen.input",
            {"session_id": session_id, "event": {"t": "move", "x": 0.5, "y": 0.5}},
        )
        assert injected[-1] == (1280, 1024)
        assert len(x11_calls) == calls_before_cache + 1
        await request(client, "screen.close", {"session_id": session_id})


async def test_finish_releases_control_and_audits_when_db_write_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.computer import indicator
    from sevn.computer import screen as screen_service
    from sevn.computer.control import is_paused

    load_modules("sevn.http")
    async with connected(tmp_path, monkeypatch) as (_, client):
        bot = await _bot(client)
        opened, _ = await request(
            client,
            "screen.open",
            {"bot_id": bot["id"], "source": "browser", "mode": "control"},
        )
        session_id = ok(opened)["session_id"]
        assert is_paused(bot["id"]) is True
        assert any(item["session_id"] == session_id for item in indicator.active())

        def broken_db() -> object:
            raise RuntimeError("database unavailable")

        monkeypatch.setattr(screen_service, "db_session", broken_db)
        closed, _ = await request(client, "screen.close", {"session_id": session_id})
        assert ok(closed)["closed"] is True
        assert is_paused(bot["id"]) is False
        assert not any(item["session_id"] == session_id for item in indicator.active())
        with sqlite3.connect(tmp_path / "sevn.db") as db:
            payloads = [
                json.loads(payload)
                for (payload,) in db.execute("SELECT payload FROM events WHERE type = 'audit'")
            ]
        assert any(
            item.get("action") == "screen.close" and item.get("session_id") == session_id
            for item in payloads
        )


async def test_audit_event_failure_does_not_fail_screen_open_or_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    load_modules("sevn.http")
    async with connected(tmp_path, monkeypatch) as (host, client):
        bot = await _bot(client)
        original_emit = host.hub.emit

        async def fail_audit(type_: str, entity: str, payload: dict[str, object]) -> object:
            if type_ == "audit":
                raise RuntimeError("audit event unavailable")
            return await original_emit(type_, entity, payload)

        monkeypatch.setattr(host.hub, "emit", fail_audit)
        opened, _ = await request(
            client,
            "screen.open",
            {"bot_id": bot["id"], "source": "browser", "mode": "view"},
        )
        session_id = ok(opened)["session_id"]
        closed, _ = await request(client, "screen.close", {"session_id": session_id})
        assert ok(closed)["closed"] is True
        with sqlite3.connect(tmp_path / "sevn.db") as db:
            actions = [
                action
                for (action,) in db.execute(
                    "SELECT action FROM audit_log WHERE session_id = ? ORDER BY id",
                    (session_id,),
                )
            ]
            event_count = db.execute("SELECT COUNT(*) FROM events WHERE type = 'audit'").fetchone()[
                0
            ]
        assert actions == ["screen.open", "screen.close"]
        assert event_count == 0


@pytest.mark.parametrize("method", ["screen.close", "screen.control"])
async def test_link_drop_during_teardown_releases_control(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    from sevn.computer import control, screen
    from sevn.config import Settings
    from sevn.paths import Paths
    from sevn.protocol.session import Session
    from sevn.transports import link

    load_modules("sevn.http")
    injected: list[object] = []
    reached = asyncio.Event()
    resume = asyncio.Event()

    async def inject(
        _bot: str, _source: str, event: dict[str, object], _width: int, _height: int
    ) -> None:
        injected.append(event["t"])

    monkeypatch.setattr(control, "inject_input", inject)
    held = "_mark_screen_ended" if method == "screen.close" else "_refresh_live_dimensions"
    real = getattr(screen, held)

    async def hold(*args: Any) -> Any:
        reached.set()
        await resume.wait()
        return await real(*args)

    async with connected(tmp_path, monkeypatch) as (host, client):
        bot = await _bot(client)
        sent: list[dict[str, Any]] = []

        async def capture(_self: object, _kind: int, data: dict[str, object]) -> None:
            if "text" in data:
                sent.append(json.loads(str(data["text"])))

        monkeypatch.setattr(link.LinkSupervisor, "_send_frame", capture)
        supervisor = link.LinkSupervisor(paths=Paths.from_env(), hub=host.hub, settings=Settings())
        owner = Session.for_test(scope="owner", hub=host.hub)
        answer = asyncio.get_running_loop().create_future()
        supervisor._offers["c1"] = link._PendingOffer(
            "c1", owner, answer, "owner", True, None, (), False
        )
        await supervisor._on_conn_open("c1", {})
        connection = supervisor._connections["c1"].connection

        def send(req_id: str, name: str, params: dict[str, object]) -> None:
            connection.feed_text(json.dumps({"t": "req", "id": req_id, "m": name, "p": params}))

        async def reply(req_id: str) -> dict[str, Any]:
            await _until(lambda: any(item.get("id") == req_id for item in sent))
            return ok(next(item for item in sent if item.get("id") == req_id))

        opening = {"bot_id": bot["id"], "source": "browser", "mode": "control"}
        send("1", "screen.open", opening)
        session_id = (await reply("1"))["session_id"]
        press = {"t": "down", "x": 0.5, "y": 0.5, "button": 0}
        send("2", "screen.input", {"session_id": session_id, "event": press})
        await reply("2")
        assert control.is_paused(bot["id"]) is True

        monkeypatch.setattr(screen, held, hold)
        off = {"on": False} if method == "screen.control" else {}
        send("3", method, {"session_id": session_id, **off})
        await asyncio.wait_for(reached.wait(), 5)
        drop = asyncio.create_task(supervisor._dispatch(link.KIND_CONN_CLOSE, {"conn_id": "c1"}))
        await asyncio.sleep(0.1)
        resume.set()
        await asyncio.wait_for(drop, 5)
        await _until(lambda: injected == ["down", "up"])
        await _until(lambda: not control.is_paused(bot["id"]))
        assert session_id not in screen._sessions


async def test_stop_bot_cancels_every_running_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.domain.agents import AgentService
    from support.chat import insert_job, insert_turn

    load_modules("sevn.http")
    async with connected(tmp_path, monkeypatch) as (_, client):
        bot = await _bot(client)
        turns: list[str] = []
        for text in ("drives the computer", "started later"):
            agent = await AgentService().spawn(str(bot["id"]))
            job_id = await insert_job(
                tmp_path, bot_id=str(bot["id"]), agent_id=agent.id, text=text, status="started"
            )
            turns.append(
                await insert_turn(
                    tmp_path,
                    agent_id=agent.id,
                    thread_id=agent.thread_id,
                    job_id=job_id,
                    status="running",
                )
            )
        stopped, _ = await request(client, "screen.stop_bot", {"bot_id": bot["id"]})
        assert ok(stopped)["cancelled"] is True
        with sqlite3.connect(tmp_path / "sevn.db") as db:
            rows = dict(db.execute("SELECT id, status FROM turns").fetchall())
        assert [rows[turn] for turn in turns] == ["cancelled", "cancelled"]


async def test_taking_control_stops_a_call_that_is_being_prepared(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.computer import control, gateway

    driver = fake_driver(tmp_path / "driver")
    try:
        async with computer_host(tmp_path / "home", monkeypatch, driver) as host:
            real = gateway.begin

            async def begin(*args: Any) -> str:
                action_id = await real(*args)
                control.set_paused(host.bot.id, True)
                return action_id

            monkeypatch.setattr(gateway, "begin", begin)
            try:
                await run_turn(host.bot, host.agent, [SEARCH, ("list_windows", {})])
            finally:
                control.set_paused(host.bot.id, False)
            assert driver.tool_calls() == []
    finally:
        driver.cleanup()


async def test_system_info_lists_open_views_so_a_reconnected_client_can_show_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    load_modules("sevn.http")
    async with connected(tmp_path, monkeypatch) as (_host, client):
        bot = await _bot(client)
        before, _ = await request(client, "system.info", {})
        assert ok(before)["screen_sessions"] == []
        opened, _ = await request(
            client, "screen.open", {"bot_id": bot["id"], "source": "browser", "mode": "control"}
        )
        session_id = ok(opened)["session_id"]
        during, _ = await request(client, "system.info", {})
        assert ok(during)["screen_sessions"] == [
            {
                "session_id": session_id,
                "bot_id": bot["id"],
                "source": "browser",
                "mode": "control",
                "control": True,
            }
        ]
        await request(client, "screen.close", {"session_id": session_id})
        after, _ = await request(client, "system.info", {})
        assert ok(after)["screen_sessions"] == []


@pytest.mark.parametrize("scope", ["member", "read_only"])
async def test_system_info_hides_open_views_from_other_scopes(
    monkeypatch: pytest.MonkeyPatch, scope: str
) -> None:
    from types import SimpleNamespace

    from sevn.computer import indicator
    from sevn.contracts.methods import SystemInfoParams
    from sevn.system import system_info

    active = {
        "session_id": "scr_1",
        "bot_id": "bot_1",
        "source": "host",
        "mode": "view",
        "control": False,
    }
    monkeypatch.setattr(indicator, "_active", {"scr_1": active})
    hub = SimpleNamespace(identity=SimpleNamespace(host_id="host_1", host_pubkey_fp="fp"))
    ctx: Any = SimpleNamespace(scope=scope, hub=hub)
    assert (await system_info(ctx, SystemInfoParams())).screen_sessions == []
    ctx.scope = "owner"
    assert len((await system_info(ctx, SystemInfoParams())).screen_sessions) == 1


async def test_losing_the_capture_ends_only_that_connections_video_views(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from sevn.computer import control, indicator
    from sevn.computer import screen as screen_service
    from sevn.config import Settings
    from sevn.paths import Paths
    from sevn.transports.link import KIND_SIGNAL, LinkSupervisor

    load_modules("sevn.http")
    _stub_screen_link(monkeypatch)
    async with connected(tmp_path, monkeypatch) as (_host, client):
        bot = await _bot(client)
        views = {}
        for session_id, owner, source in (
            ("scr_lost", "lost", "host"),
            ("scr_browser", "lost", "browser"),
            ("scr_other", "other", "host"),
        ):
            live: Any = screen_service._Live(
                session_id=session_id,
                bot_id=str(bot["id"]),
                device_id=None,
                source=source,  # type: ignore[arg-type] - literals from the tuple above
                mode="view",
                owner=owner,
                hub=None,  # type: ignore[arg-type] - no broadcast in this test
                control_on=False,
            )
            views[session_id] = live
            await indicator.show(
                None, session_id=session_id, bot_id=live.bot_id, source=source, mode="view"
            )
        views["scr_lost"].control_on = True
        control.set_paused(str(bot["id"]), True)
        monkeypatch.setattr(screen_service, "_sessions", views)
        hub: Any = None
        supervisor: Any = LinkSupervisor(paths=Paths.from_env(), hub=hub, settings=Settings())
        supervisor._connections["conn-1"] = SimpleNamespace(session="lost")
        await supervisor._dispatch(
            KIND_SIGNAL,
            {
                "conn_id": "conn-1",
                "json": {
                    "kind": "screen",
                    "lost": True,
                    "error": {"code": "not_available", "message": "capture stopped"},
                },
            },
        )
        try:
            await _until(lambda: "scr_lost" not in views and not supervisor._screen_tasks)
            assert set(views) == {"scr_browser", "scr_other"}
            assert {item["session_id"] for item in indicator.active()} == set(views)
            assert control.is_paused(str(bot["id"])) is False
        finally:
            for session_id in views:
                await indicator.hide(None, session_id)
