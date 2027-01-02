"""Owner controls and durable permission audits."""

import asyncio
import json

from sevn.api.errors import raise_protocol
from sevn.config import HostControlSettings, Settings
from sevn.contracts.errors import ProtocolError
from sevn.contracts.host_control import (
    AuditListParams,
    AuditPage,
    ControlConfirmParams,
    ControlConfirmResult,
    ControlSetParams,
    FsGrant,
    FsGrantList,
    FsGrantListParams,
    FsGrantParams,
    FsRevokeParams,
    FsRevokeResult,
    ProfileResult,
)
from sevn.contracts.methods import SystemInfoParams
from sevn.control import audit, confirmation, grants, operations, profile
from sevn.domain.errors import DomainError
from sevn.domain.session import open_session
from sevn.paths import Paths
from sevn.protocol.registry import Ctx, method

_UPDATE = operations.lock


@method("control.get", params=SystemInfoParams, result=ProfileResult, mutating=False)
async def control_get(_ctx: Ctx, _params: SystemInfoParams) -> ProfileResult:
    try:
        return await asyncio.to_thread(profile.effective)
    except DomainError as exc:
        raise_protocol(exc)


@method(
    "control.confirm",
    params=ControlConfirmParams,
    result=ControlConfirmResult,
    mutating=True,
    scope="owner",
)
async def control_confirm(ctx: Ctx, params: ControlConfirmParams) -> ControlConfirmResult:
    if not ctx.loopback:
        raise ProtocolError("forbidden", "confirm the requested change on the host")
    confirmation.confirm(ctx.hub, params.code)
    return ControlConfirmResult(confirmed=True)


@method("control.set", params=ControlSetParams, result=ProfileResult, mutating=True, scope="owner")
async def control_set(ctx: Ctx, params: ControlSetParams) -> ProfileResult:
    async with _UPDATE:
        try:
            return await _apply(ctx, params)
        except DomainError as exc:
            raise_protocol(exc)


async def _apply(ctx: Ctx, params: ControlSetParams) -> ProfileResult:
    home = Paths.from_env().home
    path = home / "control.toml"

    def prepare() -> tuple[HostControlSettings, ProfileResult, ProfileResult]:
        base = Settings.load().host.control
        override = profile.overrides(path)
        before = profile.resolve(base, override, home)
        merged = override.model_dump(exclude_unset=True, exclude_none=True)
        for field, value in params.patch.model_dump(exclude_unset=True).items():
            if value is None:
                merged.pop(field, None)
            else:
                merged[field] = value
        replacement = HostControlSettings.model_validate(merged)
        if "fs_extra_roots" in params.patch.model_fields_set and "fs_extra_roots" in merged:
            replacement.fs_extra_roots = profile.canonical_roots(replacement.fs_extra_roots, home)
        return replacement, before, profile.resolve(base, replacement, home)

    replacement, before, after = await asyncio.to_thread(prepare)
    if not ctx.loopback and profile.widens(before.profile, after.profile):
        confirmation.require(
            ctx.hub,
            ctx.device_id,
            before.profile,
            after.profile,
            params.patch,
            params.confirmation,
        )
    async with open_session() as session:
        row = audit.append(
            session,
            "control.set",
            device_id=ctx.device_id,
            detail={
                "fields": ",".join(sorted(params.patch.model_fields_set)),
                "level": after.profile.level,
                **_changes(before, after, params.patch.model_fields_set),
            },
            outcome="pending",
        )
        await session.commit()
        try:
            await asyncio.to_thread(profile.write_overrides, path, replacement)
        except OSError:
            row.outcome = "failed"
            await session.commit()
            raise ProtocolError("internal", "could not write host control settings") from None
        await operations.stop_disallowed(after.profile)
        row.outcome = "ok"
        await session.commit()
    await ctx.hub.emit("audit", "host", {"action": "control.set", "level": after.profile.level})
    return after


def _changes(before: ProfileResult, after: ProfileResult, fields: set[str]) -> dict[str, str]:
    """The effective value of each patched field, before and after, as JSON or plain text."""
    values: dict[str, str] = {}
    for when, result in (("before", before), ("after", after)):
        profile_values = result.profile.model_dump(mode="json", include=fields)
        for field, value in profile_values.items():
            values[f"{field}.{when}"] = value if isinstance(value, str) else json.dumps(value)
    return values


@method("audit.list", params=AuditListParams, result=AuditPage, mutating=False, scope="owner")
async def audit_list(_ctx: Ctx, params: AuditListParams) -> AuditPage:
    return await audit.page(params.after, params.limit)


@method("bots.fs_list", params=FsGrantListParams, result=FsGrantList, mutating=False, scope="owner")
async def fs_list(_ctx: Ctx, params: FsGrantListParams) -> FsGrantList:
    return FsGrantList(grants=await grants.active_grants(params.bot_id))


@method("bots.fs_grant", params=FsGrantParams, result=FsGrant, mutating=True, scope="owner")
async def fs_grant(ctx: Ctx, params: FsGrantParams) -> FsGrant:
    async with _UPDATE:
        try:
            return await grants.set_grant(
                params.bot_id, params.path, params.mode, device_id=ctx.device_id
            )
        except DomainError as exc:
            raise_protocol(exc)


@method(
    "bots.fs_revoke", params=FsRevokeParams, result=FsRevokeResult, mutating=True, scope="owner"
)
async def fs_revoke(ctx: Ctx, params: FsRevokeParams) -> FsRevokeResult:
    await grants.revoke(params.bot_id, params.path, device_id=ctx.device_id)
    return FsRevokeResult(path=params.path)
