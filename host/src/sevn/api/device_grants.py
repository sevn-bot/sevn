"""``device_grants.*`` protocol methods (plan 0085 D3). Owner only."""

from __future__ import annotations

from sevn.api.errors import raise_protocol
from sevn.contracts.devices import (
    DeviceGrantParams,
    DeviceGrantRecord,
    DeviceGrantRevokeParams,
    DeviceGrantsListParams,
    DeviceGrantsListResult,
)
from sevn.devices import grants
from sevn.domain.errors import DomainError
from sevn.protocol.registry import Ctx, method


@method(
    "device_grants.list",
    params=DeviceGrantsListParams,
    result=DeviceGrantsListResult,
    mutating=False,
    scope="owner",
)
async def device_grants_list(_ctx: Ctx, params: DeviceGrantsListParams) -> DeviceGrantsListResult:
    return DeviceGrantsListResult(
        grants=await grants.list_grants(device_id=params.device_id, bot_id=params.bot_id)
    )


@method(
    "device_grants.grant",
    params=DeviceGrantParams,
    result=DeviceGrantRecord,
    mutating=True,
    scope="owner",
)
async def device_grants_grant(ctx: Ctx, params: DeviceGrantParams) -> DeviceGrantRecord:
    try:
        return await grants.grant(
            params.device_id,
            params.bot_id,
            params.cap,
            params.options,
            by_device_id=ctx.device_id,
        )
    except DomainError as exc:
        raise_protocol(exc)


@method(
    "device_grants.revoke",
    params=DeviceGrantRevokeParams,
    result=DeviceGrantRecord,
    mutating=True,
    scope="owner",
)
async def device_grants_revoke(ctx: Ctx, params: DeviceGrantRevokeParams) -> DeviceGrantRecord:
    try:
        return await grants.revoke(params.id, by_device_id=ctx.device_id)
    except DomainError as exc:
        raise_protocol(exc)
