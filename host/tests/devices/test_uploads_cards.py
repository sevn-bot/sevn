"""Device media uploads and the device-grant card on ``pending.list`` (plan 0085 D3, D4).

W3 found two gaps W4 closes; these tests pin them (see
``.ignorelocal/test-plans/0085-device-capabilities.md``, "W4 (host)"):

- **Upload path (D4).** ``device.upload`` (mutating, ``op_id``) takes
  ``{call_id, name, mime, data}`` with ``data`` standard base64 and returns
  ``{attachment_id, size}``. Only the device session the call went to may upload, and only
  while the ``device.call`` is outstanding (sent, no ``device.result`` yet). Other sessions get
  ``not_found``; a session with no device (loopback / cookie) gets ``forbidden``. Decoded
  bytes over ``sevn.devices.uploads.MAX_UPLOAD_BYTES`` (``10 * 1024 * 1024``, D1's file cap,
  read at call time) fail with ``file_too_large``; bad base64 with ``invalid_params``.
  The bytes are stored through the existing files path: one regular file inside the bot's
  workspace, visible to ``files.list``. ``await sevn.devices.uploads.lookup(attachment_id)``
  returns the record (``id, call_id, device_id, bot_id, turn_id, name, mime, size, path``;
  ``path`` workspace-relative POSIX, ``name`` the final component of the client's name) or
  ``None``.
- **Attachments on the turn.** ``sevn.devices.tools.invoke`` keeps ``attachment_ids`` as the
  device sent them and adds ``attachments``: one ``{id, name, mime, size, path}`` per id the
  device uploaded for that call (other ids get no entry). A real turn carries the id and the
  workspace path in its messages, and the upload's ``turn_id`` is that turn.
- **Card on the wire (D3).** ``PendingRecord`` gains ``card``: ``{text, options: [{id, label}],
  device_id, cap, risk}`` for a device-grant card, ``None`` for any other approval, so clients
  can render Allow once / Always allow for this bot / Deny from ``pending.list``.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

import pytest
from support.chat import arm_home, poll_rows
from support.devices import FakeDevice, connect_device, next_device_call, send_result, wait_caps
from support.memory import MemoryHost, memory_host
from support.pairing import Device, call, op_id, owner_client, pair_device, register_methods

pytestmark = pytest.mark.xfail(strict=False, reason="green after W4")

MAX_BYTES = 10 * 1024 * 1024
PHOTO = b"\xff\xd8\xff\xe0fixture-jpeg\x00\x01\x02"
CARD_OPTIONS = [
    {"id": "allow_once", "label": "Allow once"},
    {"id": "always", "label": "Always allow for this bot"},
    {"id": "deny", "label": "Deny"},
]
RECORD_FIELDS = {"id", "call_id", "device_id", "bot_id", "turn_id", "name", "mime", "size", "path"}


@dataclass
class World:
    host: MemoryHost
    owner: Any
    phone: Device
    bot_id: str
    home: Path


def _require_w4() -> None:
    """Fail fast (not after a poll timeout) while the upload module is missing."""
    import sevn.devices.uploads as uploads

    assert uploads.__name__ == "sevn.devices.uploads"


@asynccontextmanager
async def _world(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, policy: str = "ask"
) -> AsyncIterator[World]:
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


async def _grant(world: World, cap: str) -> None:
    res = await call(
        world.owner,
        "device_grants.grant",
        {"device_id": world.phone.id, "bot_id": world.bot_id, "cap": cap, "op_id": op_id()},
    )
    assert "r" in res, res


async def _online(world: World, caps: list[str], device: Device | None = None) -> Any:
    target = device or world.phone
    client = await connect_device(world.host, target, caps=caps)
    await wait_caps(world.home, target.id, set(caps))
    return client


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


async def _upload(
    client: Any,
    call_id: str,
    raw: bytes = PHOTO,
    *,
    name: str = "photo.jpg",
    mime: str = "image/jpeg",
    data: str | None = None,
) -> dict[str, Any]:
    params = {
        "call_id": call_id,
        "name": name,
        "mime": mime,
        "data": _b64(raw) if data is None else data,
        "op_id": op_id(),
    }
    return await call(client, "device.upload", params)


def _error_code(res: dict[str, Any]) -> str:
    assert "e" in res, res
    return str(res["e"]["code"])


async def _workspace(bot_id: str) -> Path:
    from sevn.domain.bots import BotService

    return Path((await BotService().get(bot_id)).workspace_path)


@asynccontextmanager
async def _outstanding(world: World, client: Any) -> AsyncIterator[dict[str, Any]]:
    """Route one camera call to ``client`` and yield its ``device.call`` frame, unanswered.

    On exit the call is answered (if still open) so the router task settles.
    """
    from sevn.devices import router

    task = asyncio.create_task(
        router.call(
            world.host.hub,
            device_id=world.phone.id,
            cap="device.camera",
            action="photo",
            args={},
            bot_id=world.bot_id,
            turn_id="turn_test",
        )
    )
    frame: dict[str, Any] | None = None
    try:
        frame = await next_device_call(client)
        yield frame
    finally:
        if frame is None:
            task.cancel()
        elif not task.done():
            await send_result(client, frame["call_id"], data={})
        with suppress(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)


# --- contracts ------------------------------------------------------------------------------


def test_upload_method_contract_and_cap() -> None:
    _require_w4()
    import sevn.devices.uploads as uploads
    from sevn.contracts.methods import METHODS

    assert METHODS["device.upload"].mutating is True
    assert uploads.MAX_UPLOAD_BYTES == MAX_BYTES


def test_pending_record_has_card_field() -> None:
    from sevn.domain.pending import PendingRecord

    assert "card" in PendingRecord.model_fields
    plain = PendingRecord(
        id="pend_1",
        turn_id="turn_1",
        agent_id="agent_1",
        kind="approval",
        tool_call_id=None,
        name="shell",
        args={},
        status="waiting",
    )
    assert plain.card is None, "a plain approval has no card"


# --- device.upload (D4) ---------------------------------------------------------------------


async def test_upload_during_an_outstanding_call_stores_a_workspace_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _require_w4()
    import sevn.devices.uploads as uploads

    async with _world(tmp_path, monkeypatch) as world:
        client = await _online(world, ["device.camera"])
        async with _outstanding(world, client) as frame:
            res = await _upload(client, frame["call_id"])
            assert "r" in res, res
            attachment_id = res["r"]["attachment_id"]
            assert isinstance(attachment_id, str) and attachment_id
            assert res["r"]["size"] == len(PHOTO)

        record = await uploads.lookup(attachment_id)
        assert record is not None
        dumped = record.model_dump() if hasattr(record, "model_dump") else vars(record)
        assert RECORD_FIELDS <= set(dumped)
        assert record.id == attachment_id
        assert record.call_id == frame["call_id"]
        assert record.device_id == world.phone.id
        assert record.bot_id == world.bot_id
        assert record.turn_id == "turn_test"
        assert record.name == "photo.jpg"
        assert record.mime == "image/jpeg"
        assert record.size == len(PHOTO)

        relative = PurePosixPath(record.path)
        assert not relative.is_absolute()
        assert ".." not in relative.parts
        workspace = await _workspace(world.bot_id)
        stored = workspace / relative
        assert stored.is_file()
        assert stored.read_bytes() == PHOTO

        listing = await call(
            world.owner,
            "files.list",
            {"bot_id": world.bot_id, "path": str(relative.parent)},
        )
        assert "r" in listing, listing
        entries = {entry["name"]: entry for entry in listing["r"]["entries"]}
        assert entries[relative.name]["kind"] == "file"
        assert entries[relative.name]["size"] == len(PHOTO)


async def test_lookup_of_an_unknown_attachment_is_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _require_w4()
    import sevn.devices.uploads as uploads

    async with _world(tmp_path, monkeypatch):
        assert await uploads.lookup("att_missing") is None


async def test_two_uploads_with_one_name_keep_both_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _require_w4()
    import sevn.devices.uploads as uploads

    async with _world(tmp_path, monkeypatch) as world:
        client = await _online(world, ["device.camera"])
        async with _outstanding(world, client) as frame:
            first = await _upload(client, frame["call_id"], b"first")
            second = await _upload(client, frame["call_id"], b"second")
        assert "r" in first and "r" in second, (first, second)
        assert first["r"]["attachment_id"] != second["r"]["attachment_id"]
        workspace = await _workspace(world.bot_id)
        one = await uploads.lookup(first["r"]["attachment_id"])
        two = await uploads.lookup(second["r"]["attachment_id"])
        assert one is not None and two is not None
        assert one.path != two.path
        assert (workspace / one.path).read_bytes() == b"first"
        assert (workspace / two.path).read_bytes() == b"second"


@pytest.mark.parametrize(
    ("given", "kept"),
    [
        ("../../outside.txt", "outside.txt"),
        ("/etc/passwd", "passwd"),
        ("nested/dir/scan.pdf", "scan.pdf"),
        ("résumé 2026.pdf", "résumé 2026.pdf"),
    ],
)
async def test_upload_name_keeps_only_its_last_component(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, given: str, kept: str
) -> None:
    _require_w4()
    import sevn.devices.uploads as uploads

    async with _world(tmp_path, monkeypatch) as world:
        client = await _online(world, ["device.camera"])
        async with _outstanding(world, client) as frame:
            res = await _upload(client, frame["call_id"], b"x", name=given, mime="text/plain")
        assert "r" in res, res
        record = await uploads.lookup(res["r"]["attachment_id"])
        assert record is not None
        assert record.name == kept
        workspace = (await _workspace(world.bot_id)).resolve()
        stored = (workspace / record.path).resolve()
        assert stored.is_relative_to(workspace)
        assert stored.read_bytes() == b"x"
        assert not (tmp_path / "outside.txt").exists()


async def test_upload_after_the_result_is_not_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _require_w4()
    async with _world(tmp_path, monkeypatch) as world:
        client = await _online(world, ["device.camera"])
        async with _outstanding(world, client) as frame:
            call_id = frame["call_id"]
            await send_result(client, call_id, data={})
        assert _error_code(await _upload(client, call_id)) == "not_found"


async def test_upload_for_an_unknown_call_is_not_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _require_w4()
    async with _world(tmp_path, monkeypatch) as world:
        client = await _online(world, ["device.camera"])
        assert _error_code(await _upload(client, "dcall_missing")) == "not_found"


async def test_upload_from_another_device_is_not_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _require_w4()
    import sevn.devices.uploads as uploads

    async with _world(tmp_path, monkeypatch) as world:
        laptop = await pair_device(world.host, world.owner, name="Laptop")
        phone_client = await _online(world, ["device.camera"])
        laptop_client = await _online(world, ["device.camera"], device=laptop)
        async with _outstanding(world, phone_client) as frame:
            res = await _upload(laptop_client, frame["call_id"])
            assert _error_code(res) == "not_found"
            # The rightful device can still upload for the same call.
            mine = await _upload(phone_client, frame["call_id"])
            assert "r" in mine, mine
        record = await uploads.lookup(mine["r"]["attachment_id"])
        assert record is not None
        assert record.device_id == world.phone.id


async def test_upload_from_a_session_without_a_device_is_forbidden(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _require_w4()
    async with _world(tmp_path, monkeypatch) as world:
        client = await _online(world, ["device.camera"])
        async with _outstanding(world, client) as frame:
            res = await _upload(world.owner, frame["call_id"])
        assert _error_code(res) == "forbidden"


async def test_upload_over_ten_megabytes_is_file_too_large(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _require_w4()
    async with _world(tmp_path, monkeypatch) as world:
        client = await _online(world, ["device.camera"])
        async with _outstanding(world, client) as frame:
            res = await _upload(
                client,
                frame["call_id"],
                b"\x00" * (MAX_BYTES + 1),
                name="big.bin",
                mime="application/octet-stream",
            )
        assert _error_code(res) == "file_too_large"
        workspace = await _workspace(world.bot_id)
        assert not [path for path in workspace.rglob("big.bin")], "nothing is kept"


@pytest.mark.parametrize(("size", "accepted"), [(8, True), (9, False)])
async def test_upload_cap_is_inclusive_and_read_at_call_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, size: int, accepted: bool
) -> None:
    _require_w4()
    import sevn.devices.uploads as uploads

    monkeypatch.setattr(uploads, "MAX_UPLOAD_BYTES", 8)
    async with _world(tmp_path, monkeypatch) as world:
        client = await _online(world, ["device.camera"])
        async with _outstanding(world, client) as frame:
            res = await _upload(client, frame["call_id"], b"a" * size)
        if accepted:
            assert "r" in res, res
            assert res["r"]["size"] == size
        else:
            assert _error_code(res) == "file_too_large"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("data", "not base64 @@"),
        ("name", ""),
        ("mime", ""),
    ],
)
async def test_upload_rejects_bad_params(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str, value: str
) -> None:
    _require_w4()
    async with _world(tmp_path, monkeypatch) as world:
        client = await _online(world, ["device.camera"])
        async with _outstanding(world, client) as frame:
            params: dict[str, Any] = {
                "call_id": frame["call_id"],
                "name": "photo.jpg",
                "mime": "image/jpeg",
                "data": _b64(PHOTO),
                "op_id": op_id(),
            }
            params[field] = value
            res = await call(client, "device.upload", params)
        assert _error_code(res) == "invalid_params"


# --- attachments reach the tool result and the turn -----------------------------------------


def _uploading_responder(
    client: Any, raw: bytes, uploaded: list[str], *, extra_ids: list[str] | None = None
) -> Any:
    """A device that uploads ``raw`` for each call, records the id, then answers with it."""

    async def respond(frame: dict[str, Any]) -> dict[str, Any]:
        res = await _upload(client, frame["call_id"], raw)
        assert "r" in res, res
        uploaded.append(res["r"]["attachment_id"])
        ids = [res["r"]["attachment_id"], *(extra_ids or [])]
        return {"data": {"width": 640}, "attachment_ids": ids}

    return respond


async def test_invoke_describes_the_uploaded_attachments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _require_w4()
    import sevn.devices.uploads as uploads
    from sevn.devices.tools import invoke

    async with _world(tmp_path, monkeypatch) as world:
        await _grant(world, "device.camera")
        client = await _online(world, ["device.camera"])
        uploaded: list[str] = []
        fake = FakeDevice(
            client,
            respond=_uploading_responder(client, PHOTO, uploaded, extra_ids=["att_not_uploaded"]),
        ).start()
        try:
            result = await invoke(_deps(world), "device.camera.photo", {"device": world.phone.id})
        finally:
            await fake.stop()
        assert len(uploaded) == 1
        attachment_id = uploaded[0]
        assert result["attachment_ids"] == [attachment_id, "att_not_uploaded"]
        record = await uploads.lookup(attachment_id)
        assert record is not None
        assert result["attachments"] == [
            {
                "id": attachment_id,
                "name": "photo.jpg",
                "mime": "image/jpeg",
                "size": len(PHOTO),
                "path": record.path,
            }
        ], "only ids uploaded for this call are described"


async def test_turn_photo_upload_lands_on_the_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _require_w4()
    import sevn.devices.uploads as uploads
    from fakes.models import function_model
    from sevn.runtime.models import use_model
    from sevn.runtime.worker import bind

    async with _world(tmp_path, monkeypatch) as world:
        await _grant(world, "device.camera")
        client = await _online(world, ["device.camera"])
        uploaded: list[str] = []
        fake = FakeDevice(client, respond=_uploading_responder(client, PHOTO, uploaded)).start()
        try:
            use_model(
                function_model(
                    [
                        [
                            {
                                "kind": "tool",
                                "name": "search_tools",
                                "args": {"queries": ["device.camera.photo"]},
                            }
                        ],
                        [
                            {
                                "kind": "tool",
                                "name": "device.camera.photo",
                                "args": {"device": world.phone.id},
                            }
                        ],
                        [{"kind": "text", "text": "Done."}],
                    ]
                )
            )
            bind(world.host.hub)
            sent = await call(
                world.owner,
                "messages.send",
                {"bot_id": world.bot_id, "text": "take a photo", "op_id": op_id()},
            )
            assert "r" in sent, sent
            rows = await poll_rows(
                world.home,
                "SELECT id, status, model_messages FROM turns ORDER BY started_at",
                (),
                lambda found: bool(found) and found[-1]["status"] == "done",
            )
        finally:
            await fake.stop()
        assert len(fake.calls) == 1
        turn = rows[-1]
        messages = str(turn["model_messages"])
        assert len(uploaded) == 1
        record = await uploads.lookup(uploaded[0])
        assert record is not None
        assert record.turn_id == turn["id"], "the upload belongs to the turn that made the call"
        assert record.bot_id == world.bot_id
        assert record.id in messages
        assert record.path in messages, "the model can find the file in the workspace"
        assert ((await _workspace(world.bot_id)) / record.path).read_bytes() == PHOTO


# --- the card on pending.list (D3) ----------------------------------------------------------


async def _pending(world: World) -> list[dict[str, Any]]:
    await poll_rows(
        world.home,
        "SELECT id FROM pending_requests WHERE status = 'waiting'",
        (),
        bool,
    )
    listed = await call(world.owner, "pending.list", {})
    assert "r" in listed, listed
    return list(listed["r"]["pending"])


async def _turn(world: World, name: str, args: dict[str, Any], text: str) -> None:
    from fakes.models import function_model
    from sevn.runtime.models import use_model
    from sevn.runtime.worker import bind

    use_model(
        function_model(
            [
                [{"kind": "tool", "name": "search_tools", "args": {"queries": [name]}}],
                [{"kind": "tool", "name": name, "args": args}],
                [{"kind": "text", "text": "Done."}],
            ]
        )
    )
    bind(world.host.hub)
    sent = await call(
        world.owner, "messages.send", {"bot_id": world.bot_id, "text": text, "op_id": op_id()}
    )
    assert "r" in sent, sent


async def test_pending_list_carries_the_device_grant_card(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _world(tmp_path, monkeypatch) as world:
        fake = FakeDevice(await _online(world, ["device.camera"])).start()
        try:
            await _turn(world, "device.camera.photo", {"device": world.phone.id}, "take a photo")
            pending = await _pending(world)
        finally:
            await fake.stop()
        assert len(pending) == 1, pending
        record = pending[0]
        assert record["name"] == "device.camera.photo"
        assert record["card"] == {
            "text": "Let Nimbus use Phone's camera?",
            "options": CARD_OPTIONS,
            "device_id": world.phone.id,
            "cap": "device.camera",
            "risk": "medium",
        }
        assert fake.calls == []


async def test_pending_list_floor_approval_has_no_card(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _world(tmp_path, monkeypatch, policy="auto") as world:
        await _grant(world, "device.shell")
        fake = FakeDevice(await _online(world, ["device.shell"])).start()
        try:
            await _turn(
                world,
                "device.shell.run",
                {"device": world.phone.id, "command": "uptime", "timeout_s": 30},
                "how long has the laptop been up?",
            )
            pending = await _pending(world)
        finally:
            await fake.stop()
        assert len(pending) == 1, pending
        assert pending[0]["name"] == "device.shell.run"
        assert "card" in pending[0], "the field is always present"
        assert pending[0]["card"] is None
