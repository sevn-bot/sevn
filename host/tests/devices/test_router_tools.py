"""Device calls routed to live sessions, device tools, risk floors and audit (plan 0085 D1, D4, D5).

Contracts pinned here (see ``.ignorelocal/test-plans/0085-device-capabilities.md``):
- Frames ``DeviceCall`` (``t = "device.call"``: ``call_id, cap, action, args, bot_id, turn_id``)
  and ``DeviceResult`` (``t = "device.result"``: ``call_id, ok, data?, attachment_ids?, error?``,
  ``error`` an ``ErrorBody``), both in ``FRAME_MODELS``. ``ErrorCode`` gains ``device_offline``,
  ``device_refused`` and ``device_timeout``.
- ``sevn.devices.router``: ``call(hub, *, device_id, cap, action, args, bot_id, turn_id,
  timeout_s=None) -> DeviceResult`` sends one ``device.call`` to the device's newest live session
  and waits for its ``device.result``. ``DeviceCallError(ProtocolError)`` carries
  ``device_offline`` (no live session, raised at once, nothing queued; also when the session
  closes mid-call), ``device_refused`` (``data = {"reason": <reason>}``, reason in the message)
  or ``device_timeout``. A result is accepted only from the device the call went to.
  ``DEFAULT_TIMEOUT_S = 60.0``, ``TIMEOUTS[(cap, action)]`` (notify 600 s, files.pick 300 s) and
  ``timeout_for(cap, action)`` read at call time.
- ``sevn.devices.tools``: toolset ``devices`` (K-REG, loaded by ``register_feature_tools``), all
  names deferred, none eager. ``toolset(deps)`` returns ``device.list`` plus the D1 tools of every
  capability an online device advertises. ``invoke(deps, name, args, *, approved=False)`` runs one
  tool through the hub of the bound worker; ``args["device"]`` is the device id.
  ``risk_of(name, *, precise=False)``, ``FLOORS`` and ``decide(name, *, granted, bot_policy,
  host_allow_all) -> "allow" | "ask" | "card"``. Without a live grant a call raises
  ``pydantic_ai.ApprovalRequired`` whose metadata is the three-button card; floors ask with a
  plain approval even under ``auto`` or a bot-level ``allow_all``; host ``allow_all`` removes it.
- ``pending.answer`` on a device-grant card takes ``option_id`` ``allow_once`` / ``always`` /
  ``deny``; ``always`` creates the grant. Every routed call writes one ``audit_log`` row
  (``actor="bot"``, ``action=<tool>``, ``device_id``, ``bot_id``, ``detail["cap"]``, ``outcome``)
  with no args or media in it.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from support.chat import arm_home, fetch_all, poll_rows
from support.devices import (
    ACTIONS,
    REASONS,
    FakeDevice,
    assert_no_device_call,
    audit_rows,
    connect_device,
    next_device_call,
    refusal,
    send_result,
    tool_names,
    wait_caps,
)
from support.memory import MemoryHost, memory_host
from support.pairing import Device, call, op_id, owner_client, pair_device, register_methods

pytestmark = pytest.mark.xfail(strict=False, reason="green after W3")

CARD_IDS = ["allow_once", "always", "deny"]
CARD_LABELS = ["Allow once", "Always allow for this bot", "Deny"]
ALL_TOOLS = {"device.list"} | {name for cap in ACTIONS for name in tool_names(cap)}


@dataclass
class World:
    host: MemoryHost
    owner: Any
    phone: Device
    bot_id: str
    home: Path


def _require_w3() -> None:
    """Fail fast (not after a poll timeout) while ``sevn.devices`` router and tools are missing."""
    import sevn.devices.router as router
    import sevn.devices.tools as tools

    assert router.__name__ == "sevn.devices.router"
    assert tools.__name__ == "sevn.devices.tools"


@asynccontextmanager
async def _world(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, policy: str = "ask"
) -> AsyncIterator[World]:
    _require_w3()
    arm_home(monkeypatch, tmp_path)
    async with memory_host(tmp_path, monkeypatch) as host:
        register_methods()
        owner = await owner_client(host)
        phone = await pair_device(host, owner, name="Phone")
        created = await call(
            owner, "bots.create", {"name": "Nimbus", "approval_policy": policy, "op_id": op_id()}
        )
        assert "r" in created, created
        yield World(host=host, owner=owner, phone=phone, bot_id=created["r"]["id"], home=tmp_path)


def _deps(world: World) -> Any:
    from sevn.runtime.worker import bind
    from sevn.tools.registry import TurnDeps

    bind(world.host.hub)
    return TurnDeps(bot_id=world.bot_id, agent_id="agent_test", turn_id="turn_test")


async def _grant(
    world: World, cap: str, options: dict[str, Any] | None = None, *, device: Device | None = None
) -> dict[str, Any]:
    params: dict[str, Any] = {
        "device_id": (device or world.phone).id,
        "bot_id": world.bot_id,
        "cap": cap,
        "op_id": op_id(),
    }
    if options is not None:
        params["options"] = options
    res = await call(world.owner, "device_grants.grant", params)
    assert "r" in res, res
    return res["r"]


async def _online(world: World, caps: list[str], device: Device | None = None) -> Any:
    target = device or world.phone
    client = await connect_device(world.host, target, caps=caps)
    await wait_caps(world.home, target.id, set(caps))
    return client


async def _route(world: World, **overrides: Any) -> Any:
    from sevn.devices import router

    params: dict[str, Any] = {
        "device_id": world.phone.id,
        "cap": "device.camera",
        "action": "photo",
        "args": {"facing": "user"},
        "bot_id": world.bot_id,
        "turn_id": "turn_test",
    }
    params.update(overrides)
    return await router.call(world.host.hub, **params)


async def _still_open(client: Any) -> None:
    me = await call(client, "devices.self", {})
    assert "r" in me, me


# --- frames ---------------------------------------------------------------------------------


def test_device_call_and_result_frames_round_trip() -> None:
    from typing import get_args

    from sevn.contracts.errors import ErrorCode
    from sevn.contracts.frames import (
        FRAME_MODELS,
        DeviceCall,
        DeviceResult,
        FrameError,
        dump,
        parse,
    )

    sent = {
        "t": "device.call",
        "call_id": "dcall_1",
        "cap": "device.camera",
        "action": "photo",
        "args": {"facing": "environment"},
        "bot_id": "bot_1",
        "turn_id": "turn_1",
    }
    frame = parse(json.dumps(sent))
    assert isinstance(frame, DeviceCall)
    assert json.loads(dump(frame)) == sent

    ok = {
        "t": "device.result",
        "call_id": "dcall_1",
        "ok": True,
        "data": {"width": 640},
        "attachment_ids": ["att_1"],
    }
    parsed = parse(json.dumps(ok))
    assert isinstance(parsed, DeviceResult)
    assert parsed.ok is True
    assert parsed.attachment_ids == ["att_1"]
    assert json.loads(dump(parsed)) == ok

    refused = {
        "t": "device.result",
        "call_id": "dcall_2",
        "ok": False,
        "error": refusal("user_denied"),
    }
    failed = parse(json.dumps(refused))
    assert isinstance(failed, DeviceResult)
    assert failed.error is not None
    assert failed.error.code == "device_refused"
    assert failed.error.data == {"reason": "user_denied"}

    assert DeviceCall in FRAME_MODELS
    assert DeviceResult in FRAME_MODELS
    with pytest.raises(FrameError):
        parse('{"t":"device.result","ok":true}')
    with pytest.raises(FrameError):
        parse('{"t":"device.call","call_id":"x","cap":"device.camera"}')
    codes = set(get_args(ErrorCode.__value__))
    assert {"device_offline", "device_refused", "device_timeout"} <= codes


# --- router (D4) ----------------------------------------------------------------------------


async def test_call_goes_to_the_newest_live_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _world(tmp_path, monkeypatch) as world:
        older = await _online(world, ["device.camera"])
        newer = await _online(world, ["device.camera"])
        task = asyncio.create_task(_route(world, args={"facing": "environment"}))
        frame = await next_device_call(newer)
        assert frame["cap"] == "device.camera"
        assert frame["action"] == "photo"
        assert frame["args"] == {"facing": "environment"}
        assert frame["bot_id"] == world.bot_id
        assert frame["turn_id"] == "turn_test"
        assert isinstance(frame["call_id"], str) and frame["call_id"]
        await assert_no_device_call(older)
        await send_result(
            newer, frame["call_id"], data={"width": 640}, attachment_ids=["att_photo"]
        )
        result = await asyncio.wait_for(task, 2)
        assert result.ok is True
        assert result.call_id == frame["call_id"]
        assert result.data == {"width": 640}
        assert result.attachment_ids == ["att_photo"]

        # The newest session goes away: the next call reaches the one that is left.
        await newer.close(1000, "tab closed")
        await asyncio.sleep(0.2)
        second = asyncio.create_task(_route(world))
        frame = await next_device_call(older)
        await send_result(older, frame["call_id"], data={})
        assert (await asyncio.wait_for(second, 2)).ok is True


async def test_offline_device_fails_at_once_and_nothing_is_queued(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.contracts.errors import ProtocolError
    from sevn.devices.router import DeviceCallError

    async with _world(tmp_path, monkeypatch) as world:
        loop = asyncio.get_running_loop()
        started = loop.time()
        with pytest.raises(DeviceCallError) as caught:
            await _route(world)
        assert loop.time() - started < 1.0, "offline must not wait for the 60 s timeout"
        assert isinstance(caught.value, ProtocolError)
        assert caught.value.code == "device_offline"
        assert caught.value.message

        # The device comes online later: the failed call was never queued for it.
        client = await _online(world, ["device.camera"])
        await assert_no_device_call(client, 0.5)

        # And once it disconnects again, calls fail fast again.
        await client.close(1000, "gone")
        await asyncio.sleep(0.2)
        with pytest.raises(DeviceCallError) as again:
            await _route(world)
        assert again.value.code == "device_offline"


@pytest.mark.parametrize("reason", REASONS)
async def test_device_refusal_reason_passes_through(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    from sevn.devices.router import DeviceCallError

    async with _world(tmp_path, monkeypatch) as world:
        client = await _online(world, ["device.camera"])
        task = asyncio.create_task(_route(world))
        frame = await next_device_call(client)
        await send_result(client, frame["call_id"], ok=False, error=refusal(reason))
        with pytest.raises(DeviceCallError) as caught:
            await asyncio.wait_for(task, 2)
        assert caught.value.code == "device_refused"
        assert caught.value.data == {"reason": reason}
        assert reason in caught.value.message


async def test_timeout_then_late_result_is_ignored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.devices.router import DeviceCallError

    async with _world(tmp_path, monkeypatch) as world:
        client = await _online(world, ["device.camera"])
        task = asyncio.create_task(_route(world, timeout_s=0.2))
        frame = await next_device_call(client)
        with pytest.raises(DeviceCallError) as caught:
            await asyncio.wait_for(task, 2)
        assert caught.value.code == "device_timeout"
        await send_result(client, frame["call_id"], data={"late": True})
        await _still_open(client)


def test_timeouts_per_action() -> None:
    from sevn.devices import router

    assert router.DEFAULT_TIMEOUT_S == 60.0
    assert router.timeout_for("device.camera", "photo") == 60.0
    assert router.timeout_for("device.location", "get") == 60.0
    assert router.timeout_for("device.notify", "send") == 600.0
    assert router.timeout_for("device.files", "pick") == 300.0
    assert router.timeout_for("device.files", "read") == 60.0


async def test_a_result_from_another_device_is_ignored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.devices.router import DeviceCallError

    async with _world(tmp_path, monkeypatch) as world:
        laptop = await pair_device(world.host, world.owner, name="Laptop")
        phone_client = await _online(world, ["device.camera"])
        laptop_client = await _online(world, ["device.camera"], device=laptop)
        task = asyncio.create_task(_route(world, timeout_s=0.5))
        frame = await next_device_call(phone_client)
        await send_result(laptop_client, frame["call_id"], data={"forged": True})
        with pytest.raises(DeviceCallError) as caught:
            await asyncio.wait_for(task, 2)
        assert caught.value.code == "device_timeout"


async def test_unknown_call_id_is_ignored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async with _world(tmp_path, monkeypatch) as world:
        client = await _online(world, ["device.camera"])
        await send_result(client, "dcall_unknown", data={})
        await _still_open(client)
        task = asyncio.create_task(_route(world))
        frame = await next_device_call(client)
        await send_result(client, frame["call_id"], data={"real": True})
        assert (await asyncio.wait_for(task, 2)).data == {"real": True}


async def test_concurrent_calls_resolve_by_call_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _world(tmp_path, monkeypatch) as world:
        client = await _online(world, ["device.camera", "device.location"])
        photo = asyncio.create_task(_route(world))
        first = await next_device_call(client)
        where = asyncio.create_task(
            _route(world, cap="device.location", action="get", args={"precise": False})
        )
        second = await next_device_call(client)
        assert first["call_id"] != second["call_id"]
        await send_result(client, second["call_id"], data={"lat": 52.37, "lon": 4.9})
        await send_result(client, first["call_id"], attachment_ids=["att_photo"], data={})
        assert (await asyncio.wait_for(where, 2)).data == {"lat": 52.37, "lon": 4.9}
        assert (await asyncio.wait_for(photo, 2)).attachment_ids == ["att_photo"]


async def test_session_closing_mid_call_is_offline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.devices.router import DeviceCallError

    async with _world(tmp_path, monkeypatch) as world:
        client = await _online(world, ["device.camera"])
        task = asyncio.create_task(_route(world))
        await next_device_call(client)
        await client.close(1000, "tab closed")
        with pytest.raises(DeviceCallError) as caught:
            await asyncio.wait_for(task, 1.5)
        assert caught.value.code == "device_offline"


# --- risk policy (D5, A.4) ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "precise", "risk"),
    [
        ("device.shell.run", False, "high"),
        ("device.files.read", False, "high"),
        ("device.screen.capture", False, "medium"),
        ("device.camera.photo", False, "medium"),
        ("device.camera.clip", False, "medium"),
        ("device.location.get", False, "medium"),
        ("device.location.get", True, "high"),
        ("device.notify.send", False, "low"),
    ],
)
def test_risk_of_device_tools(name: str, precise: bool, risk: str) -> None:
    from sevn.devices.tools import risk_of

    assert risk_of(name, precise=precise) == risk


def test_floors_are_shell_run_and_files_read() -> None:
    from sevn.devices.tools import FLOORS

    assert set(FLOORS) == {"device.shell.run", "device.files.read"}


@pytest.mark.parametrize("policy", ["ask", "auto", "allow_all"])
@pytest.mark.parametrize(
    ("name", "granted", "host_allow_all", "expected"),
    [
        ("device.camera.photo", False, False, "card"),
        ("device.shell.run", False, False, "card"),
        ("device.camera.photo", True, False, "allow"),
        ("device.location.get", True, False, "allow"),
        ("device.notify.send", True, False, "allow"),
        ("device.screen.capture", True, False, "allow"),
        ("device.shell.run", True, False, "ask"),
        ("device.files.read", True, False, "ask"),
        ("device.shell.run", True, True, "allow"),
        ("device.files.read", True, True, "allow"),
    ],
)
def test_decide_table(
    policy: str, name: str, granted: bool, host_allow_all: bool, expected: str
) -> None:
    """No grant -> the card. A grant is the owner's standing yes, except for the two floors,
    which ask under every bot policy (``auto`` and bot-level ``allow_all`` included) until the
    host-wide ``allow_all`` removes the prompt."""
    from sevn.devices.tools import decide

    assert (
        decide(name, granted=granted, bot_policy=policy, host_allow_all=host_allow_all) == expected
    )


# --- tools (D1, D5) -------------------------------------------------------------------------


def test_devices_toolset_is_registered_and_deferred() -> None:
    from sevn.tools.registry import _toolsets, register_feature_tools

    register_feature_tools()
    registered = _toolsets["devices"]
    assert ALL_TOOLS <= registered.deferred
    assert registered.eager.isdisjoint(ALL_TOOLS)


@pytest.mark.parametrize("cap", sorted(ACTIONS))
async def test_tools_follow_online_caps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cap: str
) -> None:
    from sevn.devices.tools import toolset

    async with _world(tmp_path, monkeypatch) as world:
        deps = _deps(world)
        offline = set(toolset(deps))
        assert offline & (ALL_TOOLS - {"device.list"}) == set()
        client = await _online(world, [cap])
        assert set(toolset(deps)) == {"device.list"} | tool_names(cap)
        await client.close(1000, "gone")
        await asyncio.sleep(0.2)
        assert set(toolset(deps)) & (ALL_TOOLS - {"device.list"}) == set()


async def test_device_list_shows_online_devices_and_caps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.devices.tools import invoke

    async with _world(tmp_path, monkeypatch) as world:
        laptop = await pair_device(world.host, world.owner, name="Laptop")
        await _online(world, ["device.camera", "device.location"])
        listed = await invoke(_deps(world), "device.list", {})
        devices = listed["devices"]
        assert [row["id"] for row in devices] == [world.phone.id]
        assert laptop.id not in json.dumps(listed)
        assert devices[0]["name"] == "Phone"
        assert set(devices[0]["caps"]) == {"device.camera", "device.location"}


async def test_no_grant_asks_with_the_three_button_card(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pydantic_ai import ApprovalRequired
    from sevn.devices.tools import invoke

    async with _world(tmp_path, monkeypatch) as world:
        client = await _online(world, ["device.camera"])
        with pytest.raises(ApprovalRequired) as caught:
            await invoke(_deps(world), "device.camera.photo", {"device": world.phone.id})
        card = caught.value.metadata
        assert card is not None
        assert card["text"] == "Let Nimbus use Phone's camera?"
        assert [option["id"] for option in card["options"]] == CARD_IDS
        assert [option["label"] for option in card["options"]] == CARD_LABELS
        assert card["device_id"] == world.phone.id
        assert card["cap"] == "device.camera"
        await assert_no_device_call(client)
        assert not [row for row in audit_rows(world.home) if row["outcome"] == "ok"]


async def test_offline_device_fails_before_any_card(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.devices.router import DeviceCallError
    from sevn.devices.tools import invoke

    async with _world(tmp_path, monkeypatch) as world:
        with pytest.raises(DeviceCallError) as caught:
            await invoke(_deps(world), "device.camera.photo", {"device": world.phone.id})
        assert caught.value.code == "device_offline"


@pytest.mark.parametrize("policy", ["ask", "auto", "allow_all"])
async def test_granted_camera_runs_returns_attachments_and_audits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, policy: str
) -> None:
    from sevn.devices.tools import invoke

    async def photo(_call: dict[str, Any]) -> dict[str, Any]:
        return {"data": {"width": 640, "height": 480}, "attachment_ids": ["att_photo_1"]}

    async with _world(tmp_path, monkeypatch, policy=policy) as world:
        await _grant(world, "device.camera")
        fake = FakeDevice(await _online(world, ["device.camera"]), respond=photo).start()
        try:
            result = await invoke(
                _deps(world), "device.camera.photo", {"device": world.phone.id, "facing": "user"}
            )
        finally:
            await fake.stop()
        assert result["attachment_ids"] == ["att_photo_1"]
        assert result["data"] == {"width": 640, "height": 480}
        assert len(fake.calls) == 1
        assert fake.calls[0]["args"]["facing"] == "user"
        assert "device" not in fake.calls[0]["args"], "the device id is routing, not an argument"
        rows = audit_rows(world.home, "device.camera.photo")
        assert len(rows) == 1
        row = rows[0]
        assert row["actor"] == "bot"
        assert row["bot_id"] == world.bot_id
        assert row["device_id"] == world.phone.id
        assert row["outcome"] == "ok"
        assert row["detail"]["cap"] == "device.camera"


@pytest.mark.parametrize("policy", ["ask", "auto", "allow_all"])
@pytest.mark.parametrize(
    ("name", "cap", "args"),
    [
        ("device.shell.run", "device.shell", {"command": "uptime", "timeout_s": 30}),
        ("device.files.read", "device.files", {"path": "Documents/notes.txt"}),
    ],
)
async def test_floors_ask_even_with_a_grant(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    policy: str,
    name: str,
    cap: str,
    args: dict[str, Any],
) -> None:
    from pydantic_ai import ApprovalRequired
    from sevn.devices.tools import invoke

    async with _world(tmp_path, monkeypatch, policy=policy) as world:
        await _grant(world, cap)
        fake = FakeDevice(await _online(world, [cap])).start()
        try:
            with pytest.raises(ApprovalRequired) as caught:
                await invoke(_deps(world), name, {"device": world.phone.id, **args})
            metadata = caught.value.metadata or {}
            assert "options" not in metadata, "a floor is a plain approve / deny prompt"
            await asyncio.sleep(0.2)
            assert fake.calls == []
            await invoke(_deps(world), name, {"device": world.phone.id, **args}, approved=True)
            assert len(fake.calls) == 1
            assert fake.calls[0]["action"] == name.rsplit(".", 1)[1]
        finally:
            await fake.stop()


@pytest.mark.parametrize(
    ("name", "cap", "args"),
    [
        ("device.shell.run", "device.shell", {"command": "uptime", "timeout_s": 30}),
        ("device.files.read", "device.files", {"path": "Documents/notes.txt"}),
    ],
)
async def test_host_allow_all_removes_the_floor_prompt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    cap: str,
    args: dict[str, Any],
) -> None:
    from sevn.devices.tools import invoke

    async with _world(tmp_path, monkeypatch, policy="auto") as world:
        switched = await call(
            world.owner,
            "host.set_sandbox_mode",
            {"mode": "allow_all", "confirm": "I understand", "op_id": op_id()},
        )
        assert "r" in switched, switched
        await _grant(world, cap)
        fake = FakeDevice(await _online(world, [cap])).start()
        try:
            await invoke(_deps(world), name, {"device": world.phone.id, **args})
        finally:
            await fake.stop()
        assert len(fake.calls) == 1


@pytest.mark.parametrize(
    ("name", "args", "code"),
    [
        ("device.camera.clip", {"seconds": 11}, "invalid_params"),
        ("device.shell.run", {"command": "uptime", "timeout_s": 121}, "invalid_params"),
        ("device.camera.zoom", {}, "invalid_params"),
        ("device.camera.photo", {"device": "dev_missing"}, "not_found"),
    ],
)
async def test_bad_calls_are_refused_before_anything_is_sent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    args: dict[str, Any],
    code: str,
) -> None:
    from sevn.devices.tools import invoke
    from sevn.domain.errors import DomainError

    async with _world(tmp_path, monkeypatch) as world:
        for cap in ("device.camera", "device.shell"):
            await _grant(world, cap)
        client = await _online(world, ["device.camera", "device.shell"])
        full = {"device": world.phone.id, **args}
        with pytest.raises(DomainError) as caught:
            await invoke(_deps(world), name, full, approved=True)
        assert caught.value.code == code
        assert caught.value.message
        await assert_no_device_call(client)


@pytest.mark.parametrize(
    ("options", "asked", "sent"),
    [
        ({"precise": True}, False, True),
        ({}, True, False),
        (None, False, False),
    ],
)
async def test_location_precision_comes_from_the_grant(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    options: dict[str, Any] | None,
    asked: bool,
    sent: bool,
) -> None:
    """D1: coarse unless the grant says ``precise``. The bot cannot ask its way to precise."""
    from sevn.devices.tools import invoke

    async def where(_call: dict[str, Any]) -> dict[str, Any]:
        return {"data": {"lat": 52.37, "lon": 4.9}}

    async with _world(tmp_path, monkeypatch, policy="auto") as world:
        await _grant(world, "device.location", options)
        fake = FakeDevice(await _online(world, ["device.location"]), respond=where).start()
        try:
            await invoke(
                _deps(world),
                "device.location.get",
                {"device": world.phone.id, "precise": asked},
            )
        finally:
            await fake.stop()
        assert fake.calls[0]["args"]["precise"] is sent


@pytest.mark.parametrize("reason", REASONS)
async def test_refusals_reach_the_tool_and_the_audit_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    from sevn.devices.router import DeviceCallError
    from sevn.devices.tools import invoke

    async def refuse(_call: dict[str, Any]) -> dict[str, Any]:
        return {"ok": False, "error": refusal(reason)}

    async with _world(tmp_path, monkeypatch) as world:
        await _grant(world, "device.camera")
        fake = FakeDevice(await _online(world, ["device.camera"]), respond=refuse).start()
        try:
            with pytest.raises(DeviceCallError) as caught:
                await invoke(_deps(world), "device.camera.photo", {"device": world.phone.id})
        finally:
            await fake.stop()
        assert caught.value.code == "device_refused"
        assert caught.value.data == {"reason": reason}
        rows = audit_rows(world.home, "device.camera.photo")
        assert [row["outcome"] for row in rows] == ["device_refused"]


async def test_offline_call_is_audited(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from sevn.devices.router import DeviceCallError
    from sevn.devices.tools import invoke

    async with _world(tmp_path, monkeypatch) as world:
        await _grant(world, "device.camera")
        with pytest.raises(DeviceCallError):
            await invoke(_deps(world), "device.camera.photo", {"device": world.phone.id})
        rows = audit_rows(world.home, "device.camera.photo")
        assert [row["outcome"] for row in rows] == ["device_offline"]
        assert rows[0]["device_id"] == world.phone.id


async def test_notify_timeout_returns_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D1: ``device.notify.send`` returns the chosen action, or ``timeout`` when nobody answers."""
    from sevn.devices import router
    from sevn.devices.tools import invoke

    async def silent(_call: dict[str, Any]) -> None:
        return None

    monkeypatch.setitem(router.TIMEOUTS, ("device.notify", "send"), 0.2)
    async with _world(tmp_path, monkeypatch) as world:
        await _grant(world, "device.notify")
        fake = FakeDevice(await _online(world, ["device.notify"]), respond=silent).start()
        try:
            result = await invoke(
                _deps(world),
                "device.notify.send",
                {"device": world.phone.id, "title": "Lunch", "body": "Order now?"},
            )
        finally:
            await fake.stop()
        assert result["data"] == {"action": "timeout"}
        assert result["attachment_ids"] == []


async def test_other_actions_time_out_with_device_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.devices import router
    from sevn.devices.router import DeviceCallError
    from sevn.devices.tools import invoke

    async def silent(_call: dict[str, Any]) -> None:
        return None

    monkeypatch.setitem(router.TIMEOUTS, ("device.camera", "photo"), 0.2)
    async with _world(tmp_path, monkeypatch) as world:
        await _grant(world, "device.camera")
        fake = FakeDevice(await _online(world, ["device.camera"]), respond=silent).start()
        try:
            with pytest.raises(DeviceCallError) as caught:
                await invoke(_deps(world), "device.camera.photo", {"device": world.phone.id})
        finally:
            await fake.stop()
        assert caught.value.code == "device_timeout"
        rows = audit_rows(world.home, "device.camera.photo")
        assert [row["outcome"] for row in rows] == ["device_timeout"]


async def test_media_and_file_content_never_reach_the_audit_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.devices.tools import invoke

    marker = "file-content-marker-0085"

    async def read(_call: dict[str, Any]) -> dict[str, Any]:
        return {"data": {"text": marker}, "attachment_ids": ["att_notes"]}

    async with _world(tmp_path, monkeypatch, policy="auto") as world:
        await _grant(world, "device.files")
        fake = FakeDevice(await _online(world, ["device.files"]), respond=read).start()
        try:
            result = await invoke(
                _deps(world),
                "device.files.read",
                {"device": world.phone.id, "path": "Documents/notes.txt"},
                approved=True,
            )
        finally:
            await fake.stop()
        assert result["data"] == {"text": marker}
        assert result["attachment_ids"] == ["att_notes"]
        logged = json.dumps(audit_rows(world.home))
        assert marker not in logged
        assert "Documents/notes.txt" not in logged


async def test_canary_in_shell_args_stays_out_of_logs_and_audit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """K-CANARY: the command reaches the device, but no capture holds the secret."""
    from sevn.devices.tools import invoke
    from support.canary import canary

    async with _world(tmp_path, monkeypatch, policy="auto") as world:
        await _grant(world, "device.shell")
        with canary() as probe:

            async def echo(call_frame: dict[str, Any]) -> dict[str, Any]:
                return {"data": {"exit_code": 0, "stdout": probe.value, "stderr": ""}}

            fake = FakeDevice(await _online(world, ["device.shell"]), respond=echo).start()
            try:
                result = await invoke(
                    _deps(world),
                    "device.shell.run",
                    {
                        "device": world.phone.id,
                        "command": f"printf %s {probe.value}",
                        "timeout_s": 10,
                    },
                    approved=True,
                )
            finally:
                await fake.stop()
            assert probe.value in fake.calls[0]["args"]["command"], (
                "the device runs the real command"
            )
            assert probe.value not in json.dumps(result), "device output is redacted for the model"
            assert audit_rows(world.home, "device.shell.run"), "the call is audited"
            probe.assert_absent(probe.value)


# --- through a real turn (D3) ---------------------------------------------------------------


def _script(name: str, args: dict[str, Any]) -> Any:
    from fakes.models import function_model

    return function_model(
        [
            [{"kind": "tool", "name": "search_tools", "args": {"queries": [name]}}],
            [{"kind": "tool", "name": name, "args": args}],
            [{"kind": "text", "text": "Done."}],
        ]
    )


async def _send(world: World, script: Any, text: str) -> None:
    from sevn.runtime.models import use_model
    from sevn.runtime.worker import bind

    use_model(script)
    bind(world.host.hub)
    sent = await call(
        world.owner, "messages.send", {"bot_id": world.bot_id, "text": text, "op_id": op_id()}
    )
    assert "r" in sent, sent


async def _waiting(world: World) -> tuple[str, dict[str, Any]]:
    rows = await poll_rows(
        world.home,
        "SELECT id, payload FROM pending_requests WHERE status = 'waiting'",
        (),
        bool,
    )
    payload = rows[0]["payload"]
    return rows[0]["id"], json.loads(payload) if isinstance(payload, str) else payload


async def _turn_done(world: World) -> str:
    rows = await poll_rows(
        world.home,
        "SELECT status, model_messages FROM turns ORDER BY started_at",
        (),
        lambda found: bool(found) and found[-1]["status"] == "done",
    )
    return str(rows[-1]["model_messages"])


async def test_turn_card_always_allow_creates_grant_and_attaches_photo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sevn.devices.tools as device_tools

    async def photo(_call: dict[str, Any]) -> dict[str, Any]:
        return {"data": {"width": 640}, "attachment_ids": ["att_turn_photo"]}

    async with _world(tmp_path, monkeypatch) as world:
        assert device_tools.__name__ == "sevn.devices.tools"
        fake = FakeDevice(await _online(world, ["device.camera"]), respond=photo).start()
        try:
            await _send(
                world,
                _script("device.camera.photo", {"device": world.phone.id}),
                "take a photo",
            )
            pending_id, payload = await _waiting(world)
            assert payload["name"] == "device.camera.photo"
            assert payload["text"] == "Let Nimbus use Phone's camera?"
            assert [option["id"] for option in payload["options"]] == CARD_IDS
            assert [option["label"] for option in payload["options"]] == CARD_LABELS
            assert payload["device_id"] == world.phone.id
            assert payload["cap"] == "device.camera"
            assert fake.calls == []

            answered = await call(
                world.owner,
                "pending.answer",
                {"pending_id": pending_id, "option_id": "always", "op_id": op_id()},
            )
            assert "r" in answered, answered
            await fake.wait_call()
            messages = await _turn_done(world)
        finally:
            await fake.stop()
        assert "att_turn_photo" in messages, "the attachment lands on the turn"
        grants = await call(world.owner, "device_grants.list", {"bot_id": world.bot_id})
        assert [(row["device_id"], row["cap"]) for row in grants["r"]["grants"]] == [
            (world.phone.id, "device.camera")
        ]
        rows = audit_rows(world.home, "device.camera.photo")
        assert [row["outcome"] for row in rows if row["outcome"] == "ok"] == ["ok"]


@pytest.mark.parametrize("option", ["allow_once", "deny"])
async def test_turn_card_allow_once_and_deny_create_no_grant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, option: str
) -> None:
    import sevn.devices.tools as device_tools

    async with _world(tmp_path, monkeypatch) as world:
        assert device_tools.__name__ == "sevn.devices.tools"
        fake = FakeDevice(await _online(world, ["device.camera"])).start()
        try:
            await _send(
                world,
                _script("device.camera.photo", {"device": world.phone.id}),
                "take a photo",
            )
            pending_id, _payload = await _waiting(world)
            answered = await call(
                world.owner,
                "pending.answer",
                {"pending_id": pending_id, "option_id": option, "op_id": op_id()},
            )
            assert "r" in answered, answered
            await _turn_done(world)
        finally:
            await fake.stop()
        assert len(fake.calls) == (1 if option == "allow_once" else 0)
        grants = await call(world.owner, "device_grants.list", {"bot_id": world.bot_id})
        assert grants["r"]["grants"] == []


async def test_turn_floor_asks_under_auto_with_a_grant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sevn.devices.tools as device_tools

    async def ran(_call: dict[str, Any]) -> dict[str, Any]:
        return {"data": {"exit_code": 0, "stdout": "up 3 days", "stderr": ""}}

    async with _world(tmp_path, monkeypatch, policy="auto") as world:
        assert device_tools.__name__ == "sevn.devices.tools"
        await _grant(world, "device.shell")
        fake = FakeDevice(await _online(world, ["device.shell"]), respond=ran).start()
        try:
            await _send(
                world,
                _script(
                    "device.shell.run",
                    {"device": world.phone.id, "command": "uptime", "timeout_s": 30},
                ),
                "how long has the laptop been up?",
            )
            pending_id, payload = await _waiting(world)
            assert payload["name"] == "device.shell.run"
            assert "options" not in payload
            assert fake.calls == []
            answered = await call(
                world.owner,
                "pending.answer",
                {"pending_id": pending_id, "answer": "approve", "op_id": op_id()},
            )
            assert "r" in answered, answered
            call_frame = await fake.wait_call()
            messages = await _turn_done(world)
        finally:
            await fake.stop()
        assert call_frame["args"]["command"] == "uptime"
        assert "up 3 days" in messages
        assert (
            fetch_all(world.home, "SELECT id FROM pending_requests WHERE status = 'waiting'") == []
        )
