"""Owner-initiated CLI browser sign-in with ephemeral challenge details."""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from typing import Literal

from sevn.contracts.errors import ProtocolError
from sevn.contracts.methods import (
    RuntimeSigninParams,
    RuntimeSigninResult,
    RuntimeSigninStatusParams,
)
from sevn.domain.ids import new_id
from sevn.log import redact_string
from sevn.protocol.registry import Ctx, method
from sevn.runtime.installs import resolve
from sevn.runtime.runtimes.claude import blanked_env

_TIMEOUT = 15 * 60
_ANSI = re.compile(rb"\x1b\[[0-?]*[ -/]*[@-~]")
_DEVICE_URL = "https://auth.openai.com/codex/device"
_DEVICE_LINE = re.escape(_DEVICE_URL.encode("ascii")) + rb"[ \t]*\r?\n"
_CODEX_LINK = re.compile(rb"(?m)^[ \t]*" + _DEVICE_LINE)
_OPENCODE_LINK = re.compile(rb"Go to:[ \t]+" + _DEVICE_LINE)
_CODE = rb"([A-Z0-9]{3,8}-[A-Z0-9]{3,8})[ \t]*\r?\n"
_CODEX_CODE = re.compile(rb"(?<=\n)[ \t]*" + _CODE)
_OPENCODE_CODE = re.compile(rb"Enter code:[ \t]+" + _CODE)
_CURSOR_LINK = re.compile(
    rb"Open a browser and navigate to this link: "
    rb"(https://cursor\.com/loginDeepControl\?challenge=[A-Za-z0-9_-]{43}"
    rb"&uuid=[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}"
    rb"&mode=login&redirectTarget=cli(?:&supportsSelectedTeamLogin=true)?)[ \t]*\r?\n"
)
_SIGNIN_ARGS = {
    "codex": ("login", "--device-auth"),
    "opencode": (
        "--pure",
        "auth",
        "login",
        "--provider",
        "openai",
        "--method",
        "ChatGPT Pro/Plus (headless)",
    ),
    "cursor-agent": ("login",),
}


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
    args = _SIGNIN_ARGS.get(params.runtime)
    if args is None:
        raise ProtocolError("invalid_params", "sign in to this runtime from the host terminal")
    resolved = await asyncio.to_thread(resolve, params.runtime)
    if resolved is None:
        raise ProtocolError("not_found", "runtime is not installed")
    async with _start:
        if any(
            item.runtime == params.runtime and item.status == "pending"
            for item in _challenges.values()
        ):
            raise ProtocolError("op_in_progress", "a sign-in attempt is already running")
        env = {
            name: value
            for name, value in blanked_env().items()
            if value and not name.startswith("CLAUDE_")
        }
        try:
            process = await asyncio.create_subprocess_exec(
                str(resolved.path),
                *args,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env={**env, "NO_COLOR": "1", "NO_OPEN_BROWSER": "1"},
            )
        except OSError:
            raise ProtocolError("internal", "could not start runtime sign-in") from None
        try:
            async with asyncio.timeout(20):
                url, code = await _signin_prompt(process, params.runtime)
                if redact_string(url) != url or (code is not None and redact_string(code) != code):
                    raise ProtocolError("internal", "invalid sign-in prompt")
        except (TimeoutError, ProtocolError):
            await _stop(process)
            raise ProtocolError("internal", "runtime did not supply a sign-in prompt") from None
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


async def _signin_prompt(
    process: asyncio.subprocess.Process, runtime: str
) -> tuple[str, str | None]:
    if process.stdout is None:
        raise ProtocolError("internal", "sign-in output is unavailable")
    output = b""
    while chunk := await process.stdout.read(1024):
        output = (output + chunk)[-8192:]
        clean = _ANSI.sub(b"", output)
        if runtime == "cursor-agent":
            link = _CURSOR_LINK.search(clean)
            if link is not None:
                return link.group(1).decode("ascii"), None
        else:
            link_pattern = _OPENCODE_LINK if runtime == "opencode" else _CODEX_LINK
            link = link_pattern.search(clean)
            code_pattern = _OPENCODE_CODE if runtime == "opencode" else _CODEX_CODE
            if link is not None and (code := code_pattern.search(clean, link.end() - 1)):
                return _DEVICE_URL, code.group(1).decode("ascii")
    raise ProtocolError("internal", "sign-in prompt was missing")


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
