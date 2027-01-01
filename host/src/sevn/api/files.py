"""Bound workspace previews through pinned directory and file descriptors."""

import asyncio
import base64
import binascii
import os
import stat
from pathlib import Path, PurePosixPath

from sevn.api.errors import raise_protocol
from sevn.contracts.errors import ProtocolError
from sevn.contracts.methods import FilesUploadParams, FilesUploadResult
from sevn.contracts.panel import FileEntry, FilePreview, FilesList, WorkspacePath
from sevn.domain.bots import BotService
from sevn.domain.errors import DomainError
from sevn.domain.ids import new_id
from sevn.log import redact_string
from sevn.protocol.registry import Ctx, method
from sevn.sandbox.paths import directory, regular_file

_MAX_PREVIEW = 1024 * 1024
_PRIVATE = {".git", ".sevn", ".sevn-git-backup", ".env"}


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


_MAX_UPLOAD_BYTES = 25 * 1024 * 1024


def _upload_name(raw: str) -> str:
    name = raw.replace("\\", "/").replace("\x00", "").rsplit("/", 1)[-1].strip()
    name = name.lstrip(".") or "upload"
    if len(name.encode("utf-8")) > 255:
        raise ProtocolError("invalid_params", "file name is too long")
    return name


@method("files.upload", params=FilesUploadParams, result=FilesUploadResult, mutating=True)
async def upload_file(ctx: Ctx, params: FilesUploadParams) -> FilesUploadResult:
    if any(ord(ch) < 32 for ch in params.mime):
        raise ProtocolError("invalid_params", "invalid mime type")
    try:
        raw = base64.b64decode(params.data, validate=True)
    except (binascii.Error, ValueError):
        raise ProtocolError("invalid_params", "data is not standard base64") from None
    if len(raw) > _MAX_UPLOAD_BYTES:
        raise ProtocolError("file_too_large", "a shared file is at most 25 MiB")
    try:
        bot = await BotService().get(params.bot_id)
    except DomainError as exc:
        raise_protocol(exc)
    from sevn.sandbox.paths import regular_file

    attachment_id = new_id("att_")
    relative = PurePosixPath("shared", attachment_id, _upload_name(params.name))
    target = Path(bot.workspace_path) / relative

    def write_file() -> None:
        with regular_file(target, write=True, create_parents=True) as descriptor:
            view = memoryview(raw)
            while view:
                written = os.write(descriptor, view)
                view = view[written:]

    await asyncio.to_thread(write_file)
    return FilesUploadResult(
        attachment_id=attachment_id,
        path=relative.as_posix(),
        size=len(raw),
    )
