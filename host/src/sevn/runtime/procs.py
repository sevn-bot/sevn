"""Resolve CLI binaries and start subprocesses with a limited environment."""

from __future__ import annotations

import asyncio
import os
import re
import shutil
from collections.abc import Mapping
from contextlib import suppress

from opentelemetry import trace

from sevn.config import Settings
from sevn.log import redact_string
from sevn.mcp.registry import resolve_refs
from sevn.observability.propagate import child_env
from sevn.runtime.installs import resolve
from sevn.secrets.inject import resolve_env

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


async def configured_runtime_env(
    name: str,
    additions: Mapping[str, str] | None = None,
    *,
    bot_id: str | None = None,
    agent_id: str | None = None,
) -> dict[str, str]:
    settings = await asyncio.to_thread(Settings.load)
    configured = settings.runtimes.for_runtime(name).env
    values = await resolve_env(configured, bot_id=bot_id, agent_id=agent_id)
    return runtime_env(name, {**values, **(additions or {})})


async def command_for(name: str, *args: str) -> tuple[str, ...] | None:
    available = await asyncio.to_thread(resolve, name)
    return (str(available.path), *args) if available is not None else None


async def acp_command(name: str) -> tuple[str, ...] | None:
    if name == "opencode":
        return await command_for("opencode", "acp")
    spec = Settings.load().runtimes.acp.agents.get(name.removeprefix("acp:"))
    if spec is None:
        return None
    path = await asyncio.to_thread(shutil.which, spec.command)
    return (path, *spec.args) if path is not None else None


async def acp_agent_env(
    name: str, *, bot_id: str | None = None, agent_id: str | None = None
) -> dict[str, str]:
    spec = Settings.load().runtimes.acp.agents.get(name.removeprefix("acp:"))
    return (
        await resolve_refs(spec.env_refs, bot_id=bot_id, agent_id=agent_id)
        if spec is not None and name.startswith("acp:")
        else {}
    )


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


async def probe(name: str, *arguments: str, limit: int = 256) -> tuple[int, str] | None:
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
        return process.returncode or 0, redact_string(out[:limit].decode(errors="replace").strip())
    except TimeoutError:
        return None
    finally:
        await stop_process(process)


async def opencode_models() -> list[tuple[str, str, str]]:
    try:
        listed = await probe("opencode", "models", limit=64 * 1024)
    except OSError:
        return []
    if listed is None or listed[0] != 0:
        return []
    return [
        (f"opencode:{model}", "opencode", model)
        for line in listed[1].splitlines()
        if re.fullmatch(r"[a-zA-Z0-9._-]+/[a-zA-Z0-9._:/#-]+", model := line.strip())
    ]
