"""Files a device uploads for one of its calls (plan 0085 D4, D10).

A device answers a media or file action by uploading the bytes with
``device.upload`` first, then naming the returned ids in ``device.result``.
Only the session the ``device.call`` went to may upload, and only while that
call is outstanding. One request carries at most ``MAX_CHUNK_BYTES`` (the real
WebSocket closes frames over 1 MiB); larger files come in chunks under one
``upload_id``, up to ``MAX_UPLOAD_BYTES`` in all. Unfinished chunks live in
memory on the outstanding call and vanish with it; nothing of them is stored.

A finished upload is one regular file in the bot's workspace, at
``device-uploads/<attachment id>/<name>``, recorded in ``device_uploads``.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import os
from datetime import datetime
from pathlib import Path, PurePosixPath

from pydantic import BaseModel, ConfigDict
from sqlalchemy import select

from sevn.contracts.devices import DeviceUploadParams, DeviceUploadResult
from sevn.contracts.errors import ErrorCode, ProtocolError
from sevn.devices import router
from sevn.devices.router import Outstanding, PartialUpload
from sevn.domain.bots import BotService
from sevn.domain.ids import new_id
from sevn.domain.session import open_session
from sevn.sandbox.paths import regular_file
from sevn.store.db import utcnow
from sevn.store.models import DeviceUpload

MAX_CHUNK_BYTES = 512 * 1024
MAX_UPLOAD_BYTES = 10 * 1024 * 1024
UPLOAD_DIR = "device-uploads"
# Bytes, not characters: the usual file system limit for one path component.
_NAME_LIMIT = 255
_SUFFIX_LIMIT = 32
_FALLBACK_NAME = "upload"


class UploadError(ProtocolError):
    """``forbidden``, ``not_found``, ``invalid_params`` or ``file_too_large``."""

    def __init__(self, code: ErrorCode, message: str) -> None:
        super().__init__(code, message)


class UploadRecord(BaseModel):
    """One stored upload; ``path`` is workspace-relative POSIX."""

    model_config = ConfigDict(extra="forbid")

    id: str
    call_id: str
    device_id: str
    bot_id: str
    turn_id: str
    name: str
    mime: str
    size: int
    path: str
    created_at: datetime


async def upload(
    peer: object, device_id: str | None, params: DeviceUploadParams
) -> DeviceUploadResult:
    """Handle one ``device.upload`` request from the session ``peer``."""
    if device_id is None:
        raise UploadError("forbidden", "only a paired device session uploads")
    try:
        data = base64.b64decode(params.data, validate=True)
    except (binascii.Error, ValueError):
        raise UploadError("invalid_params", "data is not standard base64") from None
    call = router.outstanding(params.call_id, peer)
    if call is None:
        raise UploadError("not_found", f"no outstanding device call: {params.call_id}")
    if params.upload_id is None:
        partial = PartialUpload(
            upload_id=new_id("upl_"),
            name=_required(params.name, "name"),
            mime=_required(params.mime, "mime"),
        )
    else:
        found = call.uploads.get(params.upload_id)
        if found is None:
            raise UploadError("not_found", f"upload not found: {params.upload_id}")
        partial = found
    # Both caps are read at call time and are inclusive.
    if len(data) > MAX_CHUNK_BYTES:
        call.uploads.pop(partial.upload_id, None)
        raise UploadError("file_too_large", f"one request carries at most {MAX_CHUNK_BYTES} bytes")
    if len(partial.data) + len(data) > MAX_UPLOAD_BYTES:
        call.uploads.pop(partial.upload_id, None)
        raise UploadError("file_too_large", f"an upload is at most {MAX_UPLOAD_BYTES} bytes")
    partial.data.extend(data)
    chunked = params.upload_id is not None or params.more
    if params.more:
        call.uploads[partial.upload_id] = partial
        return DeviceUploadResult(size=len(partial.data), upload_id=partial.upload_id)
    call.uploads.pop(partial.upload_id, None)
    record = await _store(call, partial)
    return DeviceUploadResult(
        attachment_id=record.id,
        size=record.size,
        upload_id=partial.upload_id if chunked else None,
    )


async def lookup(attachment_id: str) -> UploadRecord | None:
    async with open_session() as session:
        row = await session.get(DeviceUpload, attachment_id)
        return None if row is None else _record(row)


async def for_call(call_id: str) -> list[UploadRecord]:
    """Every finished upload of one device call, oldest first."""
    async with open_session() as session:
        rows = await session.scalars(
            select(DeviceUpload)
            .where(DeviceUpload.call_id == call_id)
            .order_by(DeviceUpload.created_at, DeviceUpload.id)
        )
        return [_record(row) for row in rows]


def clean_name(raw: str) -> str:
    """The last path component of a client's file name; never hidden, never empty."""
    last = raw.replace("\\", "/").replace("\x00", "").rsplit("/", 1)[-1].strip()
    last = last.lstrip(".") or _FALLBACK_NAME
    suffix = PurePosixPath(last).suffix
    if len(suffix.encode()) > _SUFFIX_LIMIT:
        suffix = ""
    stem = last.removesuffix(suffix).encode()[: _NAME_LIMIT - len(suffix.encode())]
    return stem.decode(errors="ignore") + suffix


async def _store(call: Outstanding, partial: PartialUpload) -> UploadRecord:
    bot = await BotService().get(call.bot_id)
    attachment_id = new_id("att_")
    relative = PurePosixPath(UPLOAD_DIR, attachment_id, clean_name(partial.name))
    target = Path(bot.workspace_path) / relative
    await asyncio.to_thread(_write, target, bytes(partial.data))
    row = DeviceUpload(
        id=attachment_id,
        call_id=call.call_id,
        device_id=call.device_id,
        bot_id=call.bot_id,
        turn_id=call.turn_id,
        name=relative.name,
        mime=partial.mime,
        size=len(partial.data),
        path=str(relative),
        created_at=utcnow(),
    )
    async with open_session() as session:
        session.add(row)
        await session.commit()
        return _record(row)


def _write(target: Path, data: bytes) -> None:
    with regular_file(target, write=True, create_parents=True) as descriptor:
        os.ftruncate(descriptor, 0)
        view = memoryview(data)
        while view:
            written = os.write(descriptor, view)
            view = view[written:]


def _required(value: str | None, field: str) -> str:
    if value is None or value.strip() == "":
        raise UploadError("invalid_params", f"{field} is required to start an upload")
    return value


def _record(row: DeviceUpload) -> UploadRecord:
    return UploadRecord(
        id=row.id,
        call_id=row.call_id,
        device_id=row.device_id,
        bot_id=row.bot_id,
        turn_id=row.turn_id,
        name=row.name,
        mime=row.mime,
        size=row.size,
        path=row.path,
        created_at=row.created_at,
    )
