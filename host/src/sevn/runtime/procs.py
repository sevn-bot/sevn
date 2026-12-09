"""Resolve CLI binaries and start subprocesses with a limited environment."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Mapping
from contextlib import suppress

from opentelemetry import trace

from sevn.log import redact_string
from sevn.observability.propagate import child_env
from sevn.runtime.installs import resolve

_ALLOWED = frozenset(
    {
        "HOME",
        "PATH",
        "USER",
        "LOGNAME",
        "SHELL",
        "TMPDIR",
        "TMP",
        "TEMP",
        "LANG",
        "TERM",
        "SYSTEMROOT",
        "APPDATA",
        "LOCALAPPDATA",
        "XDG_DATA_HOME",
        "XDG_CONFIG_HOME",
        "XDG_CACHE_HOME",
        "XDG_RUNTIME_DIR",
    }
)


def runtime_env(name: str, additions: Mapping[str, str] | None = None) -> dict[str, str]:
    base = {
        key: value for key, value in os.environ.items() if key in _ALLOWED or key.startswith("LC_")
    }
    return {**base, **(additions or {}), **child_env(name, trace.get_current_span())}


async def command_for(name: str, *args: str) -> tuple[str, ...] | None:
    available = await asyncio.to_thread(resolve, name)
    return (str(available.path), *args) if available is not None else None


async def stop_process(process: asyncio.subprocess.Process) -> None:
    if process.returncode is not None:
        return
    with suppress(ProcessLookupError):
        process.terminate()
    try:
        async with asyncio.timeout(3):
            await process.wait()
    except TimeoutError:
        with suppress(ProcessLookupError):
            process.kill()
        await process.wait()


async def probe(name: str, *arguments: str) -> tuple[int, str] | None:
    command = await command_for(name, *arguments)
    if command is None:
        return None
    process = await asyncio.create_subprocess_exec(
        *command,
        env=runtime_env(name),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        async with asyncio.timeout(5):
            out, _ = await process.communicate()
        return process.returncode or 0, redact_string(out[:256].decode(errors="replace").strip())
    except TimeoutError:
        return None
    finally:
        await stop_process(process)
