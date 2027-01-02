"""Owner RPC methods for configuring MCP servers and signing them in."""

from __future__ import annotations

import asyncio
from urllib.parse import urlsplit

from sevn.config import Settings
from sevn.contracts.errors import ProtocolError
from sevn.contracts.mcp import (
    McpAddParams,
    McpAllowParams,
    McpDone,
    McpListParams,
    McpListResult,
    McpMutationParams,
    McpSecretRef,
    McpSecretRefsParams,
    McpSecretRefsResult,
    McpServerParams,
    McpTestResult,
    McpTestTool,
    McpUpdateParams,
    OAuthCompleteParams,
    OAuthStartParams,
    OAuthStartResult,
    ServerConfig,
    ServerRecord,
)
from sevn.log import redact_string
from sevn.mcp import oauth
from sevn.mcp.registry import McpRegistry, valid_endpoint
from sevn.paths import Paths
from sevn.protocol.registry import Ctx, method
from sevn.secrets.backends import open_backend
from sevn.secrets.errors import SecretsBackendError


@method("mcp.list", params=McpListParams, result=McpListResult, mutating=False, scope="owner")
async def mcp_list(_ctx: Ctx, params: McpListParams) -> McpListResult:
    return McpListResult(servers=await McpRegistry().list(params.bot_id))


@method(
    "mcp.secret_refs",
    params=McpSecretRefsParams,
    result=McpSecretRefsResult,
    mutating=False,
    scope="owner",
)
async def mcp_secret_refs(_ctx: Ctx, _params: McpSecretRefsParams) -> McpSecretRefsResult:
    def names() -> list[str]:
        return open_backend(Settings.load(), Paths.from_env()).names()

    try:
        available = await asyncio.to_thread(names)
    except SecretsBackendError as exc:
        raise ProtocolError(exc.code, str(exc)) from exc
    return McpSecretRefsResult(secrets=[McpSecretRef(name=name) for name in available])


@method("mcp.add", params=McpAddParams, result=ServerRecord, mutating=True, scope="owner")
async def mcp_add(_ctx: Ctx, params: McpAddParams) -> ServerRecord:
    return await McpRegistry().add(
        ServerConfig.model_validate(params.model_dump(exclude={"op_id"}))
    )


@method("mcp.update", params=McpUpdateParams, result=ServerRecord, mutating=True, scope="owner")
async def mcp_update(_ctx: Ctx, params: McpUpdateParams) -> ServerRecord:
    changes = params.model_dump(exclude={"op_id", "server_id"}, exclude_unset=True)
    return await McpRegistry().update(params.server_id, changes)


@method("mcp.remove", params=McpMutationParams, result=McpDone, mutating=True, scope="owner")
async def mcp_remove(_ctx: Ctx, params: McpMutationParams) -> McpDone:
    await McpRegistry().remove(params.server_id)
    return McpDone()


@method("mcp.allow", params=McpAllowParams, result=McpDone, mutating=True, scope="owner")
async def mcp_allow(_ctx: Ctx, params: McpAllowParams) -> McpDone:
    await McpRegistry().set_allowed(params.bot_id, params.server_id, True)
    return McpDone()


@method("mcp.deny", params=McpAllowParams, result=McpDone, mutating=True, scope="owner")
async def mcp_deny(_ctx: Ctx, params: McpAllowParams) -> McpDone:
    await McpRegistry().set_allowed(params.bot_id, params.server_id, False)
    return McpDone()


@method("mcp.test", params=McpServerParams, result=McpTestResult, mutating=False, scope="owner")
async def mcp_test(_ctx: Ctx, params: McpServerParams) -> McpTestResult:
    try:
        async with asyncio.timeout(15), McpRegistry().open(None, params.server_id) as session:
            listed = await session.list_tools()
    except ProtocolError:
        raise
    except Exception:  # noqa: BLE001 — SDK transport errors may contain credentials
        raise ProtocolError("invalid_params", "MCP server did not respond") from None
    return McpTestResult(
        tools=[
            McpTestTool(
                name=redact_string(tool.name),
                description=redact_string(tool.description)
                if tool.description is not None
                else None,
            )
            for tool in listed.tools
        ]
    )


@method(
    "mcp.oauth_start",
    params=OAuthStartParams,
    result=OAuthStartResult,
    mutating=True,
    scope="owner",
    stored=lambda _result: {},
)
async def mcp_oauth_start(ctx: Ctx, params: OAuthStartParams) -> OAuthStartResult:
    if ctx.loopback:
        callback = getattr(ctx, "mcp_callback_url", None)
        if not isinstance(callback, str):
            callback = f"http://127.0.0.1:{Settings.load().http.port}/oauth/mcp/callback"
    else:
        callback = params.redirect_uri
        if callback is None:
            raise ProtocolError("invalid_params", "Remote OAuth requires a client callback")
        _validate_client_callback(callback)
    return await oauth.start(
        params.server_id,
        redirect_uri=callback,
        loopback=ctx.loopback,
        device_id=ctx.device_id,
        grant=params.grant,
    )


def _validate_client_callback(callback: str) -> None:
    if callback == "sevn://oauth/callback":
        return
    valid_endpoint(callback)
    if urlsplit(callback).path != "/oauth/callback" or urlsplit(callback).query:
        raise ProtocolError("invalid_params", "Invalid client OAuth callback")


@method(
    "mcp.oauth_complete",
    params=OAuthCompleteParams,
    result=McpDone,
    mutating=True,
    scope="owner",
)
async def mcp_oauth_complete(ctx: Ctx, params: OAuthCompleteParams) -> McpDone:
    await oauth.complete(params.state, params.code, loopback=ctx.loopback, device_id=ctx.device_id)
    return McpDone()
