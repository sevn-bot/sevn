"""Owner-initiated CLI device sign-in with ephemeral challenge details."""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from typing import Literal
from urllib.parse import urlsplit

from sevn.contracts.errors import ProtocolError
from sevn.contracts.methods import (
    RuntimeSigninParams,
    RuntimeSigninResult,
    RuntimeSigninStatusParams,
)
from sevn.domain.ids import new_id
from sevn.protocol.registry import Ctx, method
from sevn.runtime.installs import resolve
from sevn.runtime.runtimes.claude import blanked_env

_TIMEOUT = 15 * 60
_ANSI = re.compile(rb"\x1b\[[0-?]*[ -/]*[@-~]")
_DEVICE_LINK = re.compile(rb"https://auth\.openai\.com/codex/device(?=\s|$)")
_DEVICE_CODE = re.compile(rb"(?<=\n)\s*([A-Z0-9]{3,8}-[A-Z0-9]{3,8})\s*(?=\n|$)")


@dataclass(slots=True)
class _Challenge:
    owner: str
    runtime: str
    status: Literal["pending", "complete", "failed"] = "pending"


_challenges: dict[str, _Challenge] = {}
_tasks: set[asyncio.Task[None]] = set()
_start = asyncio.Lock()


def _owner(ctx: Ctx) -> str:
    if ctx.scope != "owner":
        raise ProtocolError("forbidden", "forbidden")
    return ctx.device_id or "host"


def _stored(result: dict[str, object]) -> dict[str, object]:
    return {key: result[key] for key in ("request_id", "runtime", "status")}


@method(
    "runtime.signin",
    params=RuntimeSigninParams,
    result=RuntimeSigninResult,
    mutating=True,
    scope="owner",
    stored=_stored,
)
async def signin(ctx: Ctx, params: RuntimeSigninParams) -> RuntimeSigninResult:
    owner = _owner(ctx)
    if params.runtime != "codex":
        raise ProtocolError("invalid_params", "device-code sign-in is unavailable for this runtime")
    resolved = await asyncio.to_thread(resolve, params.runtime)
    if resolved is None:
        raise ProtocolError("not_found", "runtime is not installed")
    async with _start:
        if any(
            item.runtime == params.runtime and item.status == "pending"
            for item in _challenges.values()
        ):
            raise ProtocolError("op_in_progress", "a sign-in attempt is already running")
        try:
            process = await asyncio.create_subprocess_exec(
                str(resolved.path),
                "login",
                "--device-auth",
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env={**blanked_env(), "NO_COLOR": "1"},
            )
        except OSError:
            raise ProtocolError("internal", "could not start runtime sign-in") from None
        try:
            async with asyncio.timeout(20):
                url, code = await _device_prompt(process)
        except (TimeoutError, ProtocolError):
            await _stop(process)
            raise ProtocolError("internal", "runtime did not supply a device-code prompt") from None
        except asyncio.CancelledError:
            await _stop(process)
            raise
        request_id = new_id("sign_")
        item = _Challenge(owner, params.runtime)
        _challenges[request_id] = item
        task = asyncio.create_task(_finish(request_id, item, process))
        _tasks.add(task)
        task.add_done_callback(_tasks.discard)
    return RuntimeSigninResult(
        request_id=request_id, runtime=item.runtime, status=item.status, url=url, code=code
    )


@method(
    "runtime.signin.status",
    params=RuntimeSigninStatusParams,
    result=RuntimeSigninResult,
    mutating=False,
    scope="owner",
)
async def signin_status(ctx: Ctx, params: RuntimeSigninStatusParams) -> RuntimeSigninResult:
    owner = _owner(ctx)
    item = _challenges.get(params.request_id)
    if item is None or item.owner != owner:
        raise ProtocolError("not_found", "sign-in attempt not found")
    return RuntimeSigninResult(
        request_id=params.request_id, runtime=item.runtime, status=item.status
    )


async def _device_prompt(process: asyncio.subprocess.Process) -> tuple[str, str]:
    if process.stdout is None:
        raise ProtocolError("internal", "sign-in output is unavailable")
    output = b""
    while chunk := await process.stdout.read(1024):
        output = (output + chunk)[-8192:]
        clean = _ANSI.sub(b"", output)
        url = _DEVICE_LINK.search(clean)
        code = _DEVICE_CODE.search(clean, url.end()) if url is not None else None
        if url is not None and code is not None:
            href = url.group().decode("ascii")
            if urlsplit(href).hostname == "auth.openai.com":
                return href, code.group(1).decode("ascii")
    raise ProtocolError("internal", "device-code prompt was missing")


async def _finish(request_id: str, item: _Challenge, process: asyncio.subprocess.Process) -> None:
    try:
        async with asyncio.timeout(_TIMEOUT):
            if process.stdout is not None:
                while await process.stdout.read(4096):
                    pass
            item.status = "complete" if await process.wait() == 0 else "failed"
    except (TimeoutError, OSError):
        item.status = "failed"
        await _stop(process)
    except asyncio.CancelledError:
        await _stop(process)
        raise
    finally:
        asyncio.get_running_loop().call_later(180, _challenges.pop, request_id, None)


async def _stop(process: asyncio.subprocess.Process) -> None:
    if process.returncode is not None:
        return
    try:
        process.terminate()
    except ProcessLookupError:
        return
    try:
        await asyncio.wait_for(process.wait(), timeout=2)
    except TimeoutError:
        try:
            process.kill()
        except ProcessLookupError:
            pass
        await process.wait()
