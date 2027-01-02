"""Device capability review findings (plan 0085 D11, WV round 1: F1-F4, F6, F9, F11).

Contracts pinned here (see ``.ignorelocal/test-plans/0085-device-capabilities.md``, "WV-fix"):
- D11a: ``pending.list`` carries ``name``, ``args`` and ``card`` of the pending call;
  ``fleet.overview`` carries the same call, the card's ``options``, and the card's ``text`` as
  ``FleetWaiting.text`` (today that is the tool name).
- D11b: a call resumed after approval always runs. Device offline or revoked by then:
  ``device_offline``. Device online without the capability: still routed, and the device's
  ``device_refused`` (``capability_off``) comes back. One audit row each.
- D11c: cancelling a turn during its device call writes one audit row, outcome ``cancelled``.
- D11d: frame ``device.cancel`` (``DeviceCancel``: ``call_id``), host to device, when a waiting
  call times out or its turn is cancelled; only on the session the call went to, never for a
  call that was answered.
- D11g: ``device_grants.grant`` and ``device_grants.revoke`` audit rows, like ``bots.fs_grant``:
  ``actor="owner"``, ``device_id`` the acting session's device (``None`` on loopback),
  ``bot_id``, ``outcome="ok"``, ``detail = {"device_id": <granted device>, "cap": <cap>}``;
  a precise location grant adds ``"precise": "true"``. Always allow writes the same grant row.
- F11: an upload whose workspace path is unusable answers ``path_outside_workspace``; the stored
  name is at most 255 UTF-8 bytes and keeps its extension.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any

import pytest
from support.chat import poll_rows
from support.device_world import (
    World,
    device_world,
    finished_turn,
    grant,
    ok_call,
    online,
    start_turn,
    wait_offline,
    waiting_pending,
)
from support.devices import (
    FakeDevice,
    audit_rows,
    connect_device,
    next_device_call,
    refusal,
    send_result,
    wait_caps,
)
from support.memory import send_frame
from support.pairing import call, op_id, pair_device
from support.tool_names import provider_view


async def _silent(_call: dict[str, Any]) -> None:
    """A device that never answers."""
    return None


async def _cap_is_off(_call: dict[str, Any]) -> dict[str, Any]:
    return {"ok": False, "error": refusal("capability_off")}


def _route(world: World, **overrides: Any) -> Any:
    from sevn.devices import router

    params: dict[str, Any] = {
        "device_id": world.phone.id,
        "cap": "device.camera",
        "action": "photo",
        "args": {},
        "bot_id": world.bot_id,
        "turn_id": "turn_test",
    }
    params.update(overrides)
    return router.call(world.host.hub, **params)


# --- F1 / F6: clients can show the pending call (D11a) --------------------------------------

UNGRANTED = pytest.mark.parametrize(
    ("tool", "cap", "args"),
    [
        ("device.shell.run", "device.shell", {"command": "rm -rf build", "timeout_s": 30}),
        ("device.files.read", "device.files", {"path": "Documents/notes.txt"}),
    ],
)


@UNGRANTED
async def test_pending_list_carries_the_call_with_its_card(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str, cap: str, args: dict[str, Any]
) -> None:
    """Holds today: the chat card has the tool name and arguments to render."""
    async with device_world(tmp_path, monkeypatch) as world:
        fake = FakeDevice(await online(world, [cap])).start()
        try:
            await start_turn(world, tool, {"device": world.phone.id, **args})
            record = await waiting_pending(world)
        finally:
            await fake.stop()
        assert record["name"] == tool
        assert args.items() <= record["args"].items()
        assert [option["id"] for option in record["card"]["options"]] == [
            "allow_once",
            "always",
            "deny",
        ]


@UNGRANTED
async def test_fleet_overview_carries_the_card_text_and_the_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str, cap: str, args: dict[str, Any]
) -> None:
    """``FleetWaiting.text`` is the card text, not the tool name, for a device card."""
    async with device_world(tmp_path, monkeypatch) as world:
        fake = FakeDevice(await online(world, [cap])).start()
        try:
            await start_turn(world, tool, {"device": world.phone.id, **args})
            record = await waiting_pending(world)
            fleet = await call(world.owner, "fleet.overview", {})
        finally:
            await fake.stop()
        assert "r" in fleet, fleet
        (item,) = fleet["r"]["waiting"]
        assert item["kind"] == "approval"
        assert item["name"] == tool
        assert args.items() <= item["args"].items()
        assert item["options"] == record["card"]["options"]
        assert item["text"] == record["card"]["text"]


# --- F2: a call approved after the device changed (D11b) ------------------------------------


@pytest.mark.parametrize(
    ("policy", "tool", "cap", "args", "answer"),
    [
        ("ask", "device.camera.photo", "device.camera", {}, {"option_id": "allow_once"}),
        (
            "auto",
            "device.shell.run",
            "device.shell",
            {"command": "uptime"},
            {"answer": "approve"},
        ),
    ],
    ids=["card", "floor"],
)
async def test_approved_after_the_device_went_offline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    policy: str,
    tool: str,
    cap: str,
    args: dict[str, Any],
    answer: dict[str, str],
) -> None:
    async with device_world(tmp_path, monkeypatch, policy=policy) as world:
        if policy == "auto":
            await grant(world, cap)
        client = await online(world, [cap])
        fake = FakeDevice(client).start()
        try:
            await start_turn(world, tool, {"device": world.phone.id, **args})
            pending = await waiting_pending(world)
            await client.close(1000, "tab closed")
            await wait_offline(world)
            await ok_call(world.owner, "pending.answer", pending_id=pending["id"], **answer)
            turn = await finished_turn(world)
        finally:
            await fake.stop()
        messages = str(turn["model_messages"])
        assert "Unknown tool name" not in messages
        assert "device_offline" in messages
        assert [row["outcome"] for row in audit_rows(world.home, tool)] == ["device_offline"]
        assert fake.calls == []


async def test_approved_after_the_capability_was_switched_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with device_world(tmp_path, monkeypatch) as world:
        client = await online(world, ["device.camera"])
        fake = FakeDevice(client, respond=_cap_is_off).start()
        try:
            await start_turn(world, "device.camera.photo", {"device": world.phone.id})
            pending = await waiting_pending(world)
            await send_frame(client, {"t": "device.caps", "caps": []})
            await wait_caps(world.home, world.phone.id, set())
            await ok_call(
                world.owner, "pending.answer", pending_id=pending["id"], option_id="allow_once"
            )
            turn = await finished_turn(world)
        finally:
            await fake.stop()
        messages = str(turn["model_messages"])
        assert len(fake.calls) == 1, "the device decides last, so the call is still routed"
        assert "device_refused" in messages
        assert "capability_off" in messages
        rows = audit_rows(world.home, "device.camera.photo")
        assert [row["outcome"] for row in rows] == ["device_refused"]


async def test_approved_after_the_device_was_revoked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with device_world(tmp_path, monkeypatch) as world:
        fake = FakeDevice(await online(world, ["device.camera"])).start()
        try:
            await start_turn(world, "device.camera.photo", {"device": world.phone.id})
            pending = await waiting_pending(world)
            await ok_call(world.owner, "devices.revoke", id=world.phone.id)
            await wait_offline(world)
            await ok_call(
                world.owner, "pending.answer", pending_id=pending["id"], option_id="allow_once"
            )
            turn = await finished_turn(world)
        finally:
            await fake.stop()
        assert "device_offline" in str(turn["model_messages"])
        rows = audit_rows(world.home, "device.camera.photo")
        assert [(row["outcome"], row["device_id"]) for row in rows] == [
            ("device_offline", world.phone.id)
        ]
        assert fake.calls == []


@pytest.mark.parametrize("option", ["allow_once", "deny"])
async def test_an_offline_tool_is_not_offered_after_the_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, option: str
) -> None:
    """Only the answered call may use the hidden tool; the model never sees it again."""
    name = "device.camera.photo"
    offered: list[list[str]] = []
    async with device_world(tmp_path, monkeypatch) as world:
        client = await online(world, ["device.camera"])
        fake = FakeDevice(client).start()
        try:
            await start_turn(world, name, {"device": world.phone.id}, offered=offered)
            pending = await waiting_pending(world)
            before = len(offered)
            assert provider_view(name) & set(offered[-1]), "offered while the phone was online"
            await client.close(1000, "tab closed")
            await wait_offline(world)
            await ok_call(world.owner, "pending.answer", pending_id=pending["id"], option_id=option)
            await finished_turn(world)
        finally:
            await fake.stop()
        after = offered[before:]
        assert after, "the resumed turn asked the model again"
        assert all(not provider_view(name) & set(names) for names in after)
        assert all(
            "search_tools" in names or provider_view("device.list") & set(names) for names in after
        )


@pytest.mark.parametrize("stays_online", [True, False], ids=["online", "offline"])
async def test_denying_a_card_runs_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stays_online: bool
) -> None:
    async with device_world(tmp_path, monkeypatch) as world:
        client = await online(world, ["device.camera"])
        fake = FakeDevice(client).start()
        try:
            await start_turn(world, "device.camera.photo", {"device": world.phone.id})
            pending = await waiting_pending(world)
            if not stays_online:
                await client.close(1000, "tab closed")
                await wait_offline(world)
            await ok_call(world.owner, "pending.answer", pending_id=pending["id"], option_id="deny")
            turn = await finished_turn(world)
        finally:
            await fake.stop()
        messages = str(turn["model_messages"])
        assert "Unknown tool name" not in messages
        assert "device_offline" not in messages
        assert fake.calls == []
        assert audit_rows(world.home, "device.camera.photo") == []
        assert audit_rows(world.home, "device_grants.grant") == []


# --- F3 / F4: cancelled and timed-out calls (D11c, D11d) ------------------------------------


def test_device_cancel_frame_round_trips() -> None:
    from sevn.contracts.frames import FRAME_MODELS, dump, parse

    assert "DeviceCancel" in {model.__name__ for model in FRAME_MODELS}
    frame = parse('{"t":"device.cancel","call_id":"dcall_1"}')
    assert type(frame).__name__ == "DeviceCancel"
    assert parse(dump(frame)) == frame


async def test_cancelling_the_turn_audits_the_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with device_world(tmp_path, monkeypatch) as world:
        await grant(world, "device.camera")
        fake = FakeDevice(await online(world, ["device.camera"]), respond=_silent).start()
        try:
            await start_turn(world, "device.camera.photo", {"device": world.phone.id})
            frame = await fake.wait_call()
            await ok_call(world.owner, "turns.cancel", turn_id=frame["turn_id"])
            await finished_turn(world, "cancelled")
            await poll_rows(
                world.home,
                "SELECT id FROM audit_log WHERE action = 'device.camera.photo'",
                (),
                bool,
                timeout_s=2,
            )
        finally:
            await fake.stop()
        (row,) = audit_rows(world.home, "device.camera.photo")
        assert row["outcome"] == "cancelled"
        assert row["actor"] == "bot"
        assert row["device_id"] == world.phone.id
        assert row["bot_id"] == world.bot_id
        assert row["detail"] == {"cap": "device.camera"}


async def test_cancelling_the_turn_tells_the_device(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with device_world(tmp_path, monkeypatch) as world:
        await grant(world, "device.camera")
        fake = FakeDevice(await online(world, ["device.camera"]), respond=_silent).start()
        try:
            await start_turn(world, "device.camera.photo", {"device": world.phone.id})
            frame = await fake.wait_call()
            await ok_call(world.owner, "turns.cancel", turn_id=frame["turn_id"])
            assert await fake.wait_cancel() == frame["call_id"]
            await asyncio.sleep(0.1)
            assert fake.cancels == [frame["call_id"]], "one cancel per call"
        finally:
            await fake.stop()


async def test_a_timeout_tells_only_the_session_the_call_went_to(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.devices.router import DeviceCallError

    async with device_world(tmp_path, monkeypatch) as world:
        older = FakeDevice(await online(world, ["device.camera"]), respond=_silent).start()
        newer = FakeDevice(await online(world, ["device.camera"]), respond=_silent).start()
        try:
            with pytest.raises(DeviceCallError) as caught:
                await _route(world, timeout_s=0.1)
            assert caught.value.code == "device_timeout"
            assert await newer.wait_cancel() == newer.calls[0]["call_id"]
            await asyncio.sleep(0.1)
            assert older.calls == []
            assert older.cancels == []
        finally:
            await older.stop()
            await newer.stop()


async def test_an_answered_call_is_never_cancelled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first call is answered, the second times out: only the second is cancelled."""
    from sevn.devices.router import DeviceCallError

    async with device_world(tmp_path, monkeypatch) as world:
        fake = FakeDevice(await online(world, ["device.camera"])).start()
        try:
            assert (await _route(world)).ok is True
            fake.respond = _silent
            with pytest.raises(DeviceCallError):
                await _route(world, timeout_s=0.1)
            await fake.wait_cancel()
            await asyncio.sleep(0.1)
        finally:
            await fake.stop()
        assert len(fake.calls) == 2
        assert fake.cancels == [fake.calls[1]["call_id"]]


# --- F9: grants are audited (D11g) ----------------------------------------------------------


async def test_grant_and_revoke_are_audited(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with device_world(tmp_path, monkeypatch) as world:
        precise = await grant(world, "device.location", {"precise": True})
        await grant(world, "device.camera")
        await ok_call(world.owner, "device_grants.revoke", id=precise["id"])
        refused = await call(
            world.owner,
            "device_grants.grant",
            {
                "device_id": "dev_missing",
                "bot_id": world.bot_id,
                "cap": "device.camera",
                "op_id": op_id(),
            },
        )
        assert refused["e"]["code"] == "not_found"

        granted = audit_rows(world.home, "device_grants.grant")
        assert [row["detail"] for row in granted] == [
            {"device_id": world.phone.id, "cap": "device.location", "precise": "true"},
            {"device_id": world.phone.id, "cap": "device.camera"},
        ], "a refused grant writes no row"
        (revoked,) = audit_rows(world.home, "device_grants.revoke")
        assert {"device_id": world.phone.id, "cap": "device.location"}.items() <= revoked[
            "detail"
        ].items()
        for row in (*granted, revoked):
            assert row["actor"] == "owner"
            assert row["bot_id"] == world.bot_id
            assert row["device_id"] is None, "a loopback owner session has no device"
            assert row["outcome"] == "ok"


async def test_a_grant_from_an_owner_device_names_that_device(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with device_world(tmp_path, monkeypatch) as world:
        laptop = await pair_device(world.host, world.owner, scope="owner", name="Laptop")
        client = await connect_device(world.host, laptop, caps=[])
        await ok_call(
            client,
            "device_grants.grant",
            device_id=world.phone.id,
            bot_id=world.bot_id,
            cap="device.camera",
        )
        (row,) = audit_rows(world.home, "device_grants.grant")
        assert row["device_id"] == laptop.id
        assert row["detail"]["device_id"] == world.phone.id


async def test_always_allow_audits_the_grant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with device_world(tmp_path, monkeypatch) as world:
        fake = FakeDevice(await online(world, ["device.camera"])).start()
        try:
            await start_turn(world, "device.camera.photo", {"device": world.phone.id})
            pending = await waiting_pending(world)
            await ok_call(
                world.owner, "pending.answer", pending_id=pending["id"], option_id="always"
            )
            await finished_turn(world)
        finally:
            await fake.stop()
        (row,) = audit_rows(world.home, "device_grants.grant")
        assert row["actor"] == "owner"
        assert row["bot_id"] == world.bot_id
        assert row["outcome"] == "ok"
        assert row["detail"] == {"device_id": world.phone.id, "cap": "device.camera"}


async def test_always_allow_that_loses_to_a_deny_grants_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A deny stored after the card was read, but before the answer, wins over ``always``."""
    from sevn.domain.pending import PendingService

    resolve = PendingService.resolve

    async def deny_first(self: Any, pending_id: str, decision: str, **options: Any) -> Any:
        await resolve(self, pending_id, "deny")
        return await resolve(self, pending_id, decision, **options)

    async with device_world(tmp_path, monkeypatch) as world:
        fake = FakeDevice(await online(world, ["device.camera"])).start()
        try:
            await start_turn(world, "device.camera.photo", {"device": world.phone.id})
            pending = await waiting_pending(world)
            monkeypatch.setattr(PendingService, "resolve", deny_first)
            res = await call(
                world.owner,
                "pending.answer",
                {"pending_id": pending["id"], "option_id": "always", "op_id": op_id()},
            )
        finally:
            await fake.stop()
        assert res["e"]["code"] == "pending_resolved", res
        listed = await call(world.owner, "device_grants.list", {"bot_id": world.bot_id})
        assert listed["r"]["grants"] == []
        assert audit_rows(world.home, "device_grants.grant") == []


async def test_always_allow_for_a_revoked_device_leaves_the_card_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with device_world(tmp_path, monkeypatch) as world:
        fake = FakeDevice(await online(world, ["device.camera"])).start()
        try:
            await start_turn(world, "device.camera.photo", {"device": world.phone.id})
            pending = await waiting_pending(world)
            await ok_call(world.owner, "devices.revoke", id=world.phone.id)
            res = await call(
                world.owner,
                "pending.answer",
                {"pending_id": pending["id"], "option_id": "always", "op_id": op_id()},
            )
            assert res["e"]["code"] == "not_found", res
            assert (await waiting_pending(world))["id"] == pending["id"]
        finally:
            await fake.stop()


async def test_two_answers_at_once_store_only_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.domain.errors import DomainError
    from sevn.domain.pending import PendingService

    async with device_world(tmp_path, monkeypatch) as world:
        fake = FakeDevice(await online(world, ["device.camera"])).start()
        try:
            await start_turn(world, "device.camera.photo", {"device": world.phone.id})
            pending = await waiting_pending(world)
            answers = await asyncio.gather(
                *(PendingService().resolve(pending["id"], "approve") for _ in range(8)),
                return_exceptions=True,
            )
        finally:
            await fake.stop()
        refused = [item for item in answers if isinstance(item, DomainError)]
        assert [item.code for item in refused] == ["pending_resolved"] * 7, answers


# --- F11: upload path and name --------------------------------------------------------------


@asynccontextmanager
async def _outstanding(world: World) -> AsyncIterator[tuple[Any, str]]:
    """A phone client with one unanswered camera call; yields ``(client, call_id)``."""
    client = await online(world, ["device.camera"])
    task = asyncio.create_task(_route(world))
    try:
        call_id = (await next_device_call(client))["call_id"]
        yield client, call_id
        await send_result(client, call_id, data={})
        await asyncio.wait_for(task, 5)
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


async def _upload(client: Any, call_id: str, name: str) -> dict[str, Any]:
    return await call(
        client,
        "device.upload",
        {
            "call_id": call_id,
            "name": name,
            "mime": "application/pdf",
            "data": base64.b64encode(b"pdf").decode("ascii"),
            "op_id": op_id(),
        },
    )


async def _workspace(world: World) -> Path:
    from sevn.domain.bots import BotService

    return Path((await BotService().get(world.bot_id)).workspace_path)


async def test_an_unusable_upload_path_is_a_typed_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.devices.uploads import UPLOAD_DIR

    async with device_world(tmp_path, monkeypatch) as world:
        outside = tmp_path / "outside"
        outside.mkdir()
        (await _workspace(world) / UPLOAD_DIR).symlink_to(outside, target_is_directory=True)
        async with _outstanding(world) as (client, call_id):
            res = await _upload(client, call_id, "notes.pdf")
        assert res["e"]["code"] == "path_outside_workspace", res
        assert list(outside.iterdir()) == []


@pytest.mark.parametrize(
    "stem",
    ["a" * 300, "界" * 100, "x" + "😀" * 80],
    ids=["ascii", "cjk", "emoji"],
)
async def test_a_long_upload_name_fits_255_bytes_and_keeps_its_extension(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stem: str
) -> None:
    from sevn.devices import uploads

    async with device_world(tmp_path, monkeypatch) as world:
        async with _outstanding(world) as (client, call_id):
            res = await _upload(client, call_id, f"{stem}.pdf")
        assert "r" in res, res
        record = await uploads.lookup(res["r"]["attachment_id"])
        assert record is not None
        assert len(record.name.encode("utf-8")) <= 255
        assert record.name.endswith(".pdf")
        assert stem.startswith(record.name.removesuffix(".pdf")), "no split character"
        assert (await _workspace(world) / record.path).read_bytes() == b"pdf"
