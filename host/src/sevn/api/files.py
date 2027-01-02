"""Bound workspace previews and shared-file uploads through pinned descriptors."""

from __future__ import annotations

import asyncio
import base64
import binascii
import errno
import os
import shutil
import stat
import time
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from sevn.api.errors import raise_protocol
from sevn.contracts.errors import ProtocolError
from sevn.contracts.methods import (
    FilesUploadAppendParams,
    FilesUploadAppendResult,
    FilesUploadBeginParams,
    FilesUploadBeginResult,
    FilesUploadFinishParams,
    FilesUploadParams,
    FilesUploadResult,
)
from sevn.contracts.panel import FileEntry, FilePreview, FilesList, WorkspacePath
from sevn.domain.bots import BotService
from sevn.domain.errors import DomainError
from sevn.domain.ids import new_id
from sevn.log import redact_string
from sevn.protocol.registry import Ctx, method
from sevn.sandbox.paths import directory, regular_file

_MAX_PREVIEW = 1024 * 1024
_PRIVATE = {".git", ".sevn", ".sevn-git-backup", ".env"}
_MAX_UPLOAD_BYTES = 25 * 1024 * 1024
MAX_UPLOAD_BYTES = _MAX_UPLOAD_BYTES
# A single request must fit every transport frame cap (WebSocket 1 MiB, link 256 KiB
# SCTP after base64 expansion); larger files use files.upload_begin/append/finish.
MAX_SINGLE_UPLOAD_BYTES = 128 * 1024
# Base64 inflates one chunk by 4/3; 128 KiB stays under the 256 KiB SCTP message
# cap that sevn-link advertises, while still moving 25 MiB in 200 requests.
MAX_CHUNK_BYTES = 128 * 1024
MAX_UPLOADS_PER_DEVICE = 4
MAX_PENDING_BYTES_PER_DEVICE = 64 * 1024 * 1024
UPLOAD_TTL_SECONDS = 10 * 60
UPLOAD_CLEANUP_INTERVAL_SECONDS = 60
_PENDING: dict[str, _PendingUpload] = {}


def _visible(name: str) -> bool:
    folded = name.casefold()
    return folded not in _PRIVATE and not folded.startswith(".env.")


def _path(workspace: Path, raw: str) -> Path:
    path = Path(raw)
    if (
        path.is_absolute()
        or "\x00" in raw
        or any(part == ".." or not _visible(part) for part in path.parts)
    ):
        raise DomainError("path_outside_workspace", "path is outside the workspace")
    return workspace / path


def _list(path: Path) -> FilesList:
    entries: list[FileEntry] = []
    with directory(path) as fd, os.scandir(fd) as children:
        for child in children:
            if not _visible(child.name) or redact_string(child.name) != child.name:
                continue
            try:
                info = child.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            if stat.S_ISDIR(info.st_mode):
                entries.append(FileEntry(name=child.name, kind="directory", size=0))
            elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                entries.append(FileEntry(name=child.name, kind="file", size=info.st_size))
            if len(entries) > 1000:
                raise ProtocolError("invalid_params", "directory exceeds the listing limit")
    entries.sort(key=lambda entry: (entry.kind != "directory", entry.name.casefold(), entry.name))
    return FilesList(entries=entries)


def _preview(path: Path) -> FilePreview:
    with regular_file(path) as fd:
        info = os.fstat(fd)
        if info.st_nlink != 1:
            raise DomainError("path_outside_workspace", "path is outside the workspace")
        if info.st_size > _MAX_PREVIEW:
            raise ProtocolError("file_too_large", "file exceeds the 1 MiB preview limit")
        with os.fdopen(os.dup(fd), "rb") as stream:
            raw = stream.read(_MAX_PREVIEW + 1)
    if len(raw) > _MAX_PREVIEW:
        raise ProtocolError("file_too_large", "file exceeds the 1 MiB preview limit")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ProtocolError("invalid_params", "file has no text preview") from exc
    if "\x00" in text:
        raise ProtocolError("invalid_params", "file has no text preview")
    return FilePreview(text=redact_string(text))


@method("files.list", params=WorkspacePath, result=FilesList, mutating=False)
async def list_files(_ctx: Ctx, params: WorkspacePath) -> FilesList:
    try:
        bot = await BotService().get(params.bot_id)
        return await asyncio.to_thread(_list, _path(Path(bot.workspace_path), params.path))
    except DomainError as exc:
        raise_protocol(exc)


@method("files.read", params=WorkspacePath, result=FilePreview, mutating=False)
async def read_file(_ctx: Ctx, params: WorkspacePath) -> FilePreview:
    try:
        bot = await BotService().get(params.bot_id)
        return await asyncio.to_thread(_preview, _path(Path(bot.workspace_path), params.path))
    except DomainError as exc:
        raise_protocol(exc)


def _validate_upload_fields(name: str, mime: str) -> tuple[str, str]:
    if any(ord(ch) < 32 for ch in mime):
        raise ProtocolError("invalid_params", "invalid mime type")
    return _upload_name(name), mime


def _upload_name(raw: str) -> str:
    name = raw.replace("\\", "/").replace("\x00", "").rsplit("/", 1)[-1].strip()
    name = name.lstrip(".") or "upload"
    if len(name.encode("utf-8")) > 255:
        raise ProtocolError("invalid_params", "file name is too long")
    return name


def _owner(ctx: Ctx) -> str:
    if not ctx.loopback and ctx.device_id:
        return f"device:{ctx.device_id}"
    return "loopback"


@dataclass
class _PendingUpload:
    upload_id: str
    owner: str
    bot_id: str
    name: str
    mime: str
    declared_size: int | None
    data: bytearray = field(default_factory=bytearray)
    created_at: float = field(default_factory=time.monotonic)
    updated_at: float = field(default_factory=time.monotonic)


def _cleanup_expired(now: float | None = None) -> None:
    current = time.monotonic() if now is None else now
    stale = [
        upload_id
        for upload_id, upload in _PENDING.items()
        if current - upload.updated_at > UPLOAD_TTL_SECONDS
    ]
    for upload_id in stale:
        _PENDING.pop(upload_id, None)


async def upload_cleanup_loop(interval: float = UPLOAD_CLEANUP_INTERVAL_SECONDS) -> None:
    """Drop abandoned upload buffers on a timer so TTL holds on an idle host."""
    while True:
        await asyncio.sleep(interval)
        _cleanup_expired()


def _reserved_bytes(upload: _PendingUpload) -> int:
    return max(len(upload.data), upload.declared_size or 0)


def _pending_for_owner(owner: str) -> list[_PendingUpload]:
    return [upload for upload in _PENDING.values() if upload.owner == owner]


def _discard(upload_id: str) -> None:
    _PENDING.pop(upload_id, None)


def _write_upload(target: Path, data: bytes) -> None:
    try:
        with regular_file(target, write=True, create_parents=True) as descriptor:
            view = memoryview(data)
            while view:
                written = os.write(descriptor, view)
                view = view[written:]
    except DomainError as exc:
        shutil.rmtree(target.parent, ignore_errors=True)
        raise_protocol(exc)
    except OSError as exc:
        shutil.rmtree(target.parent, ignore_errors=True)
        if exc.errno in {errno.ENOSPC, errno.EDQUOT, errno.EFBIG}:
            raise ProtocolError("over_ceiling", "host storage is full") from exc
        raise ProtocolError("protocol_error", "could not store the shared file") from exc


async def _write_shared(bot_id: str, name: str, data: bytes) -> tuple[str, str]:
    try:
        bot = await BotService().get(bot_id)
    except DomainError as exc:
        raise_protocol(exc)
    attachment_id = new_id("att_")
    relative = PurePosixPath("shared", attachment_id, name)
    target = Path(bot.workspace_path) / relative
    await asyncio.to_thread(_write_upload, target, data)
    return attachment_id, relative.as_posix()


@method(
    "files.upload",
    params=FilesUploadParams,
    result=FilesUploadResult,
    mutating=True,
    scope="member",
)
async def upload_file(_ctx: Ctx, params: FilesUploadParams) -> FilesUploadResult:
    name, _mime = _validate_upload_fields(params.name, params.mime)
    try:
        raw = base64.b64decode(params.data, validate=True)
    except (binascii.Error, ValueError):
        raise ProtocolError("invalid_params", "data is not standard base64") from None
    limit = min(_MAX_UPLOAD_BYTES, MAX_SINGLE_UPLOAD_BYTES)
    if len(raw) > limit:
        raise ProtocolError(
            "file_too_large",
            f"files.upload accepts at most {limit} bytes; use files.upload_begin/append/finish",
        )
    attachment_id, path = await _write_shared(params.bot_id, name, raw)
    return FilesUploadResult(attachment_id=attachment_id, path=path, size=len(raw))


@method(
    "files.upload_begin",
    params=FilesUploadBeginParams,
    result=FilesUploadBeginResult,
    mutating=True,
    scope="member",
)
async def upload_begin(ctx: Ctx, params: FilesUploadBeginParams) -> FilesUploadBeginResult:
    _cleanup_expired()
    name, mime = _validate_upload_fields(params.name, params.mime)
    if params.size is not None and params.size > _MAX_UPLOAD_BYTES:
        raise ProtocolError("file_too_large", "a shared file is at most 25 MiB")
    owner = _owner(ctx)
    active = _pending_for_owner(owner)
    if len(active) >= MAX_UPLOADS_PER_DEVICE:
        raise ProtocolError("rate_limited", "too many unfinished uploads for this device")
    reserved = sum(_reserved_bytes(upload) for upload in active) + (params.size or 0)
    if reserved > MAX_PENDING_BYTES_PER_DEVICE:
        raise ProtocolError("over_ceiling", "unfinished uploads exceed this device's byte limit")
    # Reserve the slot before awaiting the bot lookup so concurrent begins cannot both pass.
    upload_id = new_id("upl_")
    _PENDING[upload_id] = _PendingUpload(
        upload_id=upload_id,
        owner=owner,
        bot_id=params.bot_id,
        name=name,
        mime=mime,
        declared_size=params.size,
    )
    try:
        await BotService().get(params.bot_id)
    except DomainError as exc:
        _discard(upload_id)
        raise_protocol(exc)
    except BaseException:
        _discard(upload_id)
        raise
    return FilesUploadBeginResult(
        upload_id=upload_id,
        received=0,
        chunk_size=MAX_CHUNK_BYTES,
    )


@method(
    "files.upload_append",
    params=FilesUploadAppendParams,
    result=FilesUploadAppendResult,
    mutating=True,
    scope="member",
)
async def upload_append(ctx: Ctx, params: FilesUploadAppendParams) -> FilesUploadAppendResult:
    _cleanup_expired()
    try:
        raw = base64.b64decode(params.data, validate=True)
    except (binascii.Error, ValueError):
        raise ProtocolError("invalid_params", "data is not standard base64") from None
    upload = _PENDING.get(params.upload_id)
    if upload is None or upload.owner != _owner(ctx):
        raise ProtocolError("not_found", f"upload not found: {params.upload_id}")
    if len(raw) > MAX_CHUNK_BYTES:
        _discard(params.upload_id)
        raise ProtocolError("file_too_large", f"one chunk carries at most {MAX_CHUNK_BYTES} bytes")
    total = len(upload.data) + len(raw)
    if total > _MAX_UPLOAD_BYTES or (
        upload.declared_size is not None and total > upload.declared_size
    ):
        _discard(params.upload_id)
        raise ProtocolError("file_too_large", "a shared file is at most 25 MiB")
    new_length = len(upload.data) + len(raw)
    pending = sum(
        _reserved_bytes(item)
        for item in _pending_for_owner(upload.owner)
        if item.upload_id != upload.upload_id
    )
    reserved = max(new_length, upload.declared_size or 0)
    if pending + reserved > MAX_PENDING_BYTES_PER_DEVICE:
        _discard(params.upload_id)
        raise ProtocolError("over_ceiling", "unfinished uploads exceed this device's byte limit")
    upload.data.extend(raw)
    upload.updated_at = time.monotonic()
    return FilesUploadAppendResult(upload_id=upload.upload_id, received=len(upload.data))


@method(
    "files.upload_finish",
    params=FilesUploadFinishParams,
    result=FilesUploadResult,
    mutating=True,
    scope="member",
)
async def upload_finish(ctx: Ctx, params: FilesUploadFinishParams) -> FilesUploadResult:
    _cleanup_expired()
    upload = _PENDING.get(params.upload_id)
    if upload is None or upload.owner != _owner(ctx):
        raise ProtocolError("not_found", f"upload not found: {params.upload_id}")
    if upload.declared_size is not None and len(upload.data) != upload.declared_size:
        _discard(params.upload_id)
        raise ProtocolError("invalid_params", "uploaded size does not match declared size")
    if len(upload.data) > _MAX_UPLOAD_BYTES:
        _discard(params.upload_id)
        raise ProtocolError("file_too_large", "a shared file is at most 25 MiB")
    data = bytes(upload.data)
    _discard(params.upload_id)
    attachment_id, path = await _write_shared(upload.bot_id, upload.name, data)
    return FilesUploadResult(attachment_id=attachment_id, path=path, size=len(data))
