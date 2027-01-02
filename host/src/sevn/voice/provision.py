"""Provision pinned local voice assets without exposing partial files."""

from __future__ import annotations

import asyncio
import hashlib
import os
import shutil
import tempfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Literal

import httpx

type Reason = Literal["not_provisioned", "checksum", "disk_space", "engine_error"]
type Download = Callable[[str, Path], Awaitable[None]]

_W = "https://huggingface.co/Systran/faster-whisper-small/resolve/536b0662742c02347bc0e980a01041f333bce120"
_K = "https://huggingface.co/onnx-community/Kokoro-82M-v1.0-ONNX/resolve/468588286ebb2dd77c25b9771e5d165896538cce"
_V = (
    "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/voices-v1.0.bin"
)


class VoiceUnavailable(Exception):
    def __init__(self, reason: Reason) -> None:
        self.reason = reason
        super().__init__(reason)


@dataclass(frozen=True)
class Asset:
    filename: str
    url: str
    size: int
    sha256: str


WHISPER = (
    Asset(
        "model.bin",
        f"{_W}/model.bin",
        483546902,
        "3e305921506d8872816023e4c273e75d2419fb89b24da97b4fe7bce14170d671",
    ),
    Asset(
        "config.json",
        f"{_W}/config.json",
        2370,
        "b55496ac7940a7ae47d2c01eab40edfd8701feec1229d9cce3b40014383fb828",
    ),
    Asset(
        "tokenizer.json",
        f"{_W}/tokenizer.json",
        2203239,
        "fb7b63191e9bb045082c79fd742a3106a12c99513ab30df4a0d47fa6cb6fd0ab",
    ),
    Asset(
        "vocabulary.txt",
        f"{_W}/vocabulary.txt",
        459861,
        "34ce3fe1c5041027b3f8d42912270993f986dbc4bb34cf27f951e34a1e453913",
    ),
)
KOKORO = (
    Asset(
        "model_quantized.onnx",
        f"{_K}/onnx/model_quantized.onnx",
        92361116,
        "fbae9257e1e05ffc727e951ef9b9c98418e6d79f1c9b6b13bd59f5c9028a1478",
    ),
    Asset(
        "voices-v1.0.bin",
        _V,
        28214398,
        "bca610b8308e8d99f32e6fe4197e7ec01679264efed0cac9140fe9c29f1fbf7d",
    ),
)


@lru_cache(maxsize=32)
def _digest(path: Path, size: int, modified_ns: int) -> str:
    del size, modified_ns  # included in the cache key so a replacement is rechecked
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def _matches(path: Path, size: int, checksum: str) -> bool:
    try:
        stat = path.stat()
        return stat.st_size == size and _digest(path, size, stat.st_mtime_ns) == checksum
    except FileNotFoundError:
        return False


def verify_assets(directory: Path, assets: tuple[Asset, ...]) -> None:
    for asset in assets:
        path = directory / asset.filename
        if not path.is_file():
            raise VoiceUnavailable("not_provisioned")
        if not _matches(path, asset.size, asset.sha256):
            raise VoiceUnavailable("checksum")


def _available_bytes(path: Path) -> int:
    return shutil.disk_usage(path).free


def _temporary_file(parent: Path, name: str) -> Path:
    descriptor, temp = tempfile.mkstemp(prefix=f".{name}.", suffix=".part", dir=parent)
    os.close(descriptor)
    return Path(temp)


async def _fetch(url: str, path: Path, maximum: int) -> None:
    file = await asyncio.to_thread(path.open, "wb")
    try:
        async with (
            httpx.AsyncClient(
                follow_redirects=True, timeout=httpx.Timeout(30, connect=5)
            ) as client,
            client.stream("GET", url) as response,
        ):
            response.raise_for_status()
            total = 0
            async for chunk in response.aiter_bytes(chunk_size=1024 * 1024):
                total += len(chunk)
                if total > maximum:
                    raise VoiceUnavailable("checksum")
                await asyncio.to_thread(file.write, chunk)
    finally:
        await asyncio.to_thread(file.close)


async def ensure_model(
    destination: Path,
    *,
    url: str,
    expected_size: int,
    sha256: str,
    download: Download | None = None,
    free_bytes: Callable[[Path], int] = _available_bytes,
) -> Path:
    """Download only to a disposable file and replace the cache after size and hash checks."""
    if await asyncio.to_thread(_matches, destination, expected_size, sha256):
        return destination
    await asyncio.to_thread(destination.parent.mkdir, parents=True, exist_ok=True)
    if await asyncio.to_thread(free_bytes, destination.parent) < 2 * expected_size:
        raise VoiceUnavailable("disk_space")
    partial = await asyncio.to_thread(_temporary_file, destination.parent, destination.name)
    try:
        if download is None:
            await _fetch(url, partial, expected_size)
        else:
            await download(url, partial)
        if not await asyncio.to_thread(_matches, partial, expected_size, sha256):
            raise VoiceUnavailable("checksum")
        await asyncio.to_thread(partial.replace, destination)
        return destination
    except (httpx.HTTPError, OSError) as exc:
        raise VoiceUnavailable("engine_error") from exc
    finally:
        await asyncio.to_thread(partial.unlink, missing_ok=True)


async def provision_assets(directory: Path, assets: tuple[Asset, ...]) -> None:
    for asset in assets:
        await ensure_model(
            directory / asset.filename,
            url=asset.url,
            expected_size=asset.size,
            sha256=asset.sha256,
        )
