"""Device media uploads and the device-grant card on ``pending.list`` (plan 0085 D3, D4).

W3 found two gaps W4 closes; these tests pin them (see
``.ignorelocal/test-plans/0085-device-capabilities.md``, "W4 (host)"):

- **Upload path (D4, D10).** ``device.upload`` (mutating, ``op_id``) takes
  ``{call_id, name, mime, data, more?: bool = false, upload_id?: str}`` with ``data`` standard
  base64. Without ``upload_id`` it starts an upload for ``call_id`` with ``name`` / ``mime``:
  ``more=false`` is one shot and returns ``{attachment_id, size}``; ``more=true`` returns
  ``{upload_id, size}`` (bytes so far, no ``attachment_id``). With ``upload_id`` (``call_id``
  must match it) ``data`` is appended: ``more=true`` returns ``{upload_id, size}``,
  ``more=false`` finishes with ``{attachment_id, size, upload_id}``; ``name`` / ``mime`` may be
  omitted and are ignored if sent. Only the device session the call went to may upload, and only
  while the ``device.call`` is outstanding (sent, no ``device.result`` yet). Other sessions,
  an unknown / finished / discarded ``upload_id`` or a mismatched ``call_id`` get ``not_found``;
  a session with no device (loopback / cookie) gets ``forbidden``. One request's decoded
  ``data`` is at most ``sevn.devices.uploads.MAX_CHUNK_BYTES`` (``512 * 1024``) and the running
  total at most ``MAX_UPLOAD_BYTES`` (``10 * 1024 * 1024``, D1's file cap); both inclusive and
  read at call time; over either → ``file_too_large``, and a chunked upload that goes over is
  discarded. A ``device.result`` for the call, or the session closing, discards its unfinished
  uploads. Bad base64 → ``invalid_params``. The real WebSocket keeps its 1 MiB frame cap, so
  only chunks carry large files over ``/ws``.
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
import json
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
CHUNK_BYTES = 512 * 1024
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


def _upload_params(
    call_id: str,
    raw: bytes = PHOTO,
    *,
    name: str | None = "photo.jpg",
    mime: str | None = "image/jpeg",
    data: str | None = None,
    more: bool | None = None,
    upload_id: str | None = None,
) -> dict[str, Any]:
    params: dict[str, Any] = {
        "call_id": call_id,
        "data": _b64(raw) if data is None else data,
        "op_id": op_id(),
    }
    if name is not None:
        params["name"] = name
    if mime is not None:
        params["mime"] = mime
    if more is not None:
        params["more"] = more
    if upload_id is not None:
        params["upload_id"] = upload_id
    return params


async def _upload(client: Any, call_id: str, raw: bytes = PHOTO, **kwargs: Any) -> dict[str, Any]:
    return await call(client, "device.upload", _upload_params(call_id, raw, **kwargs))


async def _chunk(
    client: Any, call_id: str, raw: bytes, upload_id: str | None, *, more: bool, **kwargs: Any
) -> dict[str, Any]:
    """One chunk: the first (``upload_id=None``) carries name and mime, follow-ups do not."""
    if upload_id is not None:
        kwargs.setdefault("name", None)
        kwargs.setdefault("mime", None)
    return await _upload(client, call_id, raw, more=more, upload_id=upload_id, **kwargs)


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
    assert uploads.MAX_CHUNK_BYTES == CHUNK_BYTES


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


async def test_one_request_over_ten_megabytes_is_file_too_large(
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


# --- chunked uploads (D10) ------------------------------------------------------------------


def _pattern(size: int, seed: int) -> bytes:
    """Deterministic, non-repeating-per-chunk bytes, so a reordered or dropped chunk shows."""
    return bytes((index * 31 + seed) % 251 for index in range(size))


async def test_chunked_upload_stores_the_concatenated_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _require_w4()
    import sevn.devices.uploads as uploads

    chunks = [_pattern(CHUNK_BYTES, 1), _pattern(CHUNK_BYTES, 2), _pattern(200 * 1024, 3)]
    whole = b"".join(chunks)
    assert len(whole) > 1024 * 1024
    async with _world(tmp_path, monkeypatch) as world:
        client = await _online(world, ["device.camera"])
        async with _outstanding(world, client) as frame:
            call_id = frame["call_id"]
            first = await _chunk(
                client, call_id, chunks[0], None, more=True, name="clip.mp4", mime="video/mp4"
            )
            assert "r" in first, first
            upload_id = first["r"]["upload_id"]
            assert isinstance(upload_id, str) and upload_id
            assert first["r"]["size"] == len(chunks[0])
            assert "attachment_id" not in first["r"] or first["r"]["attachment_id"] is None
            # A follow-up may resend name / mime; they are ignored.
            second = await _chunk(
                client, call_id, chunks[1], upload_id, more=True, name="other.bin", mime="x/y"
            )
            assert "r" in second, second
            assert second["r"]["upload_id"] == upload_id
            assert second["r"]["size"] == len(chunks[0]) + len(chunks[1])
            assert "attachment_id" not in second["r"] or second["r"]["attachment_id"] is None
            last = await _chunk(client, call_id, chunks[2], upload_id, more=False)
            assert "r" in last, last
            assert last["r"]["upload_id"] == upload_id
            assert last["r"]["size"] == len(whole)
            attachment_id = last["r"]["attachment_id"]
            assert isinstance(attachment_id, str) and attachment_id

        record = await uploads.lookup(attachment_id)
        assert record is not None
        assert record.name == "clip.mp4"
        assert record.mime == "video/mp4"
        assert record.size == len(whole)
        assert record.call_id == call_id
        workspace = await _workspace(world.bot_id)
        assert (workspace / record.path).read_bytes() == whole


async def test_a_finished_upload_id_is_not_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _require_w4()
    async with _world(tmp_path, monkeypatch) as world:
        client = await _online(world, ["device.camera"])
        async with _outstanding(world, client) as frame:
            call_id = frame["call_id"]
            first = await _chunk(client, call_id, b"ab", None, more=True)
            upload_id = first["r"]["upload_id"]
            done = await _chunk(client, call_id, b"cd", upload_id, more=False)
            assert "r" in done, done
            again = await _chunk(client, call_id, b"ef", upload_id, more=False)
            assert _error_code(again) == "not_found"


async def test_an_unknown_upload_id_is_not_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _require_w4()
    async with _world(tmp_path, monkeypatch) as world:
        client = await _online(world, ["device.camera"])
        async with _outstanding(world, client) as frame:
            res = await _chunk(client, frame["call_id"], b"ab", "upl_missing", more=False)
            assert _error_code(res) == "not_found"


async def test_an_upload_id_from_another_session_is_not_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _require_w4()
    async with _world(tmp_path, monkeypatch) as world:
        laptop = await pair_device(world.host, world.owner, name="Laptop")
        phone_client = await _online(world, ["device.camera"])
        laptop_client = await _online(world, ["device.camera"], device=laptop)
        async with _outstanding(world, phone_client) as frame:
            call_id = frame["call_id"]
            first = await _chunk(phone_client, call_id, b"ab", None, more=True)
            upload_id = first["r"]["upload_id"]
            stolen = await _chunk(laptop_client, call_id, b"zz", upload_id, more=False)
            assert _error_code(stolen) == "not_found"
            owner = await _chunk(world.owner, call_id, b"zz", upload_id, more=False)
            assert _error_code(owner) in {"forbidden", "not_found"}
            mine = await _chunk(phone_client, call_id, b"cd", upload_id, more=False)
            assert "r" in mine, mine
            assert mine["r"]["size"] == 4, "the other sessions appended nothing"


async def test_an_upload_id_with_another_call_id_is_not_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _require_w4()
    async with _world(tmp_path, monkeypatch) as world:
        client = await _online(world, ["device.camera"])
        async with (
            _outstanding(world, client) as first_call,
            _outstanding(world, client) as second_call,
        ):
            assert first_call["call_id"] != second_call["call_id"]
            started = await _chunk(client, first_call["call_id"], b"ab", None, more=True)
            upload_id = started["r"]["upload_id"]
            crossed = await _chunk(client, second_call["call_id"], b"cd", upload_id, more=False)
            assert _error_code(crossed) == "not_found"


async def test_the_device_result_discards_an_unfinished_upload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _require_w4()
    async with _world(tmp_path, monkeypatch) as world:
        client = await _online(world, ["device.camera"])
        async with _outstanding(world, client) as frame:
            call_id = frame["call_id"]
            first = await _chunk(
                client, call_id, b"partial", None, more=True, name="partial.bin", mime="x/y"
            )
            upload_id = first["r"]["upload_id"]
            await send_result(client, call_id, data={})
        later = await _chunk(client, call_id, b"rest", upload_id, more=False)
        assert _error_code(later) == "not_found"
        workspace = await _workspace(world.bot_id)
        assert not list(workspace.rglob("partial.bin")), "nothing is stored"


async def test_closing_the_session_discards_an_unfinished_upload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _require_w4()
    from sevn.devices import router
    from sevn.devices.router import DeviceCallError

    async with _world(tmp_path, monkeypatch) as world:
        client = await _online(world, ["device.camera"])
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
        frame = await next_device_call(client)
        first = await _chunk(
            client, frame["call_id"], b"partial", None, more=True, name="partial.bin", mime="x/y"
        )
        assert "r" in first, first
        await client.close(1000, "tab closed")
        with pytest.raises(DeviceCallError):
            await asyncio.wait_for(task, 2)
        await asyncio.sleep(0.05)
        workspace = await _workspace(world.bot_id)
        assert not list(workspace.rglob("partial.bin")), "nothing is stored"


@pytest.mark.parametrize(("size", "accepted"), [(4, True), (5, False)])
async def test_chunk_cap_is_inclusive_and_read_at_call_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, size: int, accepted: bool
) -> None:
    _require_w4()
    import sevn.devices.uploads as uploads

    monkeypatch.setattr(uploads, "MAX_CHUNK_BYTES", 4)
    async with _world(tmp_path, monkeypatch) as world:
        client = await _online(world, ["device.camera"])
        async with _outstanding(world, client) as frame:
            single = await _upload(client, frame["call_id"], b"a" * size)
            started = await _chunk(client, frame["call_id"], b"a" * size, None, more=True)
        if accepted:
            assert "r" in single, single
            assert "r" in started, started
        else:
            assert _error_code(single) == "file_too_large"
            assert _error_code(started) == "file_too_large"


async def test_one_request_over_the_chunk_cap_is_file_too_large(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _require_w4()
    async with _world(tmp_path, monkeypatch) as world:
        client = await _online(world, ["device.camera"])
        async with _outstanding(world, client) as frame:
            res = await _upload(client, frame["call_id"], b"\x01" * (CHUNK_BYTES + 1))
        assert _error_code(res) == "file_too_large"


async def test_a_chunked_total_over_the_cap_discards_the_upload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _require_w4()
    import sevn.devices.uploads as uploads

    monkeypatch.setattr(uploads, "MAX_UPLOAD_BYTES", 10)
    async with _world(tmp_path, monkeypatch) as world:
        client = await _online(world, ["device.camera"])
        async with _outstanding(world, client) as frame:
            call_id = frame["call_id"]
            first = await _chunk(
                client, call_id, b"123456", None, more=True, name="over.bin", mime="x/y"
            )
            assert first["r"]["size"] == 6
            upload_id = first["r"]["upload_id"]
            exact = await _chunk(client, call_id, b"7890", upload_id, more=True)
            assert exact["r"]["size"] == 10, "the total cap is inclusive"
            over = await _chunk(client, call_id, b"x", upload_id, more=False)
            assert _error_code(over) == "file_too_large"
            after = await _chunk(client, call_id, b"", upload_id, more=False)
            assert _error_code(after) == "not_found", "the partial upload is discarded"
        workspace = await _workspace(world.bot_id)
        assert not list(workspace.rglob("over.bin"))


def test_chunked_upload_over_the_real_websocket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """About 2 MiB in 512 KiB chunks over ``/ws``; one 2 MiB request is closed (1009)."""
    _require_w4()
    import time
    from urllib.parse import parse_qs, urlsplit

    from fakes.models import function_model
    from sevn.runtime.models import use_model
    from starlette.websockets import WebSocketDisconnect
    from support.chat import fetch_all, ok
    from support.devices import hello_frame
    from support.http_app import running_app
    from support.pairing import (
        ORIGIN,
        complete_frame,
        hello,
        new_device,
        sign_auth,
        unb64u,
    )
    from support.routines import open_rpc, rpc

    tailnet = "mac.tailnet.ts.net"
    remote = {"host": tailnet, "x-forwarded-for": "100.64.0.7"}
    whole = b"".join(_pattern(CHUNK_BYTES, seed) for seed in range(4))
    assert len(whole) == 2 * 1024 * 1024
    monkeypatch.setenv("SEVN_WORKSPACES", str(tmp_path / "workspaces"))

    def until(socket: Any, kind: str, limit: int = 200) -> dict[str, Any]:
        for _ in range(limit):
            frame = socket.receive_json()
            if frame.get("t") == kind:
                return frame
        raise AssertionError(f"no {kind} frame")

    def request(socket: Any, req_id: str, params: dict[str, Any]) -> dict[str, Any]:
        socket.send_json({"t": "req", "id": req_id, "m": "device.upload", "p": params})
        for _ in range(200):
            frame = socket.receive_json()
            if frame.get("t") == "res" and frame.get("id") == req_id:
                return frame
        raise AssertionError("no res frame")

    with running_app(tmp_path, monkeypatch, allowed_hosts=tailnet) as (_app, token, client):
        with client.websocket_connect("/ws") as owner:  # type: ignore[attr-defined]
            open_rpc(owner, token)
            started = ok(rpc(owner, "pairing.start", scope="member"))
            host_fp = parse_qs(urlsplit(started["qr_uri"]).query)["k"][0]
            phone = new_device()
            with client.websocket_connect("/ws", headers=remote) as pairing:  # type: ignore[attr-defined]
                pairing.send_json(hello("dev_unpaired"))
                pairing.send_json(complete_frame(started["ticket"], phone))
                phone.id = until(pairing, "paired")["device_id"]
            bot = ok(rpc(owner, "bots.create", name="Nimbus"))
            ok(
                rpc(
                    owner,
                    "device_grants.grant",
                    device_id=phone.id,
                    bot_id=bot["id"],
                    cap="device.camera",
                )
            )
            use_model(
                function_model(
                    [
                        [
                            {
                                "kind": "tool",
                                "name": "search_tools",
                                "args": {"queries": ["device.camera.clip"]},
                            }
                        ],
                        [
                            {
                                "kind": "tool",
                                "name": "device.camera.clip",
                                "args": {"device": phone.id, "seconds": 5},
                            }
                        ],
                        [{"kind": "text", "text": "Done."}],
                    ]
                )
            )
            try:
                with client.websocket_connect("/ws", headers=remote) as device:  # type: ignore[attr-defined]
                    device.send_json(hello_frame(phone.id, ["device.camera"]))
                    nonce = unb64u(until(device, "challenge")["nonce"])
                    signature = sign_auth(phone.key, nonce, ORIGIN, host_fp)
                    device.send_json({"t": "auth", "device_sig": signature})
                    until(device, "welcome")
                    ok(rpc(owner, "messages.send", bot_id=bot["id"], text="film the room"))
                    call_frame = until(device, "device.call")
                    call_id = call_frame["call_id"]

                    upload_id: str | None = None
                    final: dict[str, Any] = {}
                    for index in range(4):
                        piece = whole[index * CHUNK_BYTES : (index + 1) * CHUNK_BYTES]
                        params = _upload_params(
                            call_id,
                            piece,
                            name=None if upload_id else "room.webm",
                            mime=None if upload_id else "video/webm",
                            more=index < 3,
                            upload_id=upload_id,
                        )
                        assert len(json.dumps(params)) < 1024 * 1024, "each frame fits /ws"
                        res = request(device, f"r_up_{index}", params)
                        assert "r" in res, res
                        upload_id = res["r"]["upload_id"]
                        final = res["r"]
                    assert final["size"] == len(whole)
                    attachment_id = final["attachment_id"]
                    device.send_json(
                        {
                            "t": "device.result",
                            "call_id": call_id,
                            "ok": True,
                            "data": {"seconds": 5},
                            "attachment_ids": [attachment_id],
                        }
                    )
                    deadline = time.monotonic() + 15
                    while time.monotonic() < deadline:
                        turns = fetch_all(tmp_path, "SELECT status, model_messages FROM turns")
                        if turns and turns[-1]["status"] == "done":
                            break
                        time.sleep(0.05)
                    else:
                        raise AssertionError("the turn did not finish")
                    assert attachment_id in str(turns[-1]["model_messages"])

                    stored = list((tmp_path / "workspaces").rglob("room.webm"))
                    assert len(stored) == 1, stored
                    assert stored[0].read_bytes() == whole

                    # The same 2 MiB in one request is over the 1 MiB frame cap: closed, 1009.
                    single = _upload_params(call_id, whole, name="room.webm", mime="video/webm")
                    device.send_json(
                        {"t": "req", "id": "r_single", "m": "device.upload", "p": single}
                    )
                    with pytest.raises(WebSocketDisconnect) as closed:
                        until(device, "res")
                    assert closed.value.code == 1009
            finally:
                use_model(None)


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
