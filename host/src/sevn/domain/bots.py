"""Bot profile, workspace, and CRUD (D2, D9)."""

from __future__ import annotations

import asyncio
import shutil
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path

from pydantic import BaseModel, ConfigDict
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from sevn.config import Settings
from sevn.contracts.kinds import AccessName, ApprovalPolicy, NetworkFlag, RuntimeName
from sevn.control import profile
from sevn.domain.errors import DomainError
from sevn.domain.ids import new_id
from sevn.domain.session import open_session
from sevn.domain.workspace import purge_worktrees
from sevn.paths import Paths
from sevn.protocol.hub import Hub
from sevn.secrets.backends import open_backend
from sevn.secrets.errors import SecretNotFound
from sevn.store.db import utcnow
from sevn.store.models import Agent as AgentRow
from sevn.store.models import Bot as BotRow
from sevn.store.models import Event

_PROVIDERS = ("anthropic", "openai", "google", "openrouter")


class BotRecord(BaseModel):
    """One persisted bot, returned by the service and the protocol."""

    model_config = ConfigDict(extra="forbid")

    id: str
    name: str
    title: str
    scope: str
    instructions: str
    avatar: str
    runtime: RuntimeName
    model: str
    backup_runtime: RuntimeName | None = None
    backup_model: str | None = None
    effort: str | None
    access: AccessName
    approval_policy: ApprovalPolicy
    network: NetworkFlag
    workspace_path: str
    folder_id: str | None
    paused: bool
    can_create_bots: bool
    notifications: bool = False
    reply_aloud: bool = False
    browser_enabled: bool = True
    computer_use: bool = False
    created_by: str
    created_by_agent_id: str | None = None
    created_from_message_id: str | None = None
    creation_depth: int = 0
    created_at: datetime
    updated_at: datetime


class BotService:
    """Create, read, update, and delete bots. No bot is created at startup."""

    async def create(
        self,
        name: str,
        *,
        title: str = "",
        scope: str = "",
        instructions: str = "",
        avatar: str = "",
        runtime: RuntimeName = "pydantic_ai",
        model: str | None = None,
        effort: str | None = None,
        access: AccessName = "workspace",
        approval_policy: ApprovalPolicy = "ask",
        folder_id: str | None = None,
        paused: bool = False,
        can_create_bots: bool = True,
        notifications: bool = False,
        reply_aloud: bool = False,
        created_by: str = "user",
        network: NetworkFlag = "off",
        hub: Hub | None = None,
        prepare: Callable[[AsyncSession, BotRow], Awaitable[None]] | None = None,
    ) -> BotRecord:
        await _check_access(access)
        bot_id = new_id("bot_")
        workspace = _workspace(bot_id)
        chosen_model = model if model is not None else await asyncio.to_thread(_default_model)
        now = utcnow()
        row = BotRow(
            id=bot_id,
            name=name,
            title=title,
            scope=scope,
            instructions=instructions,
            avatar=avatar,
            runtime=runtime,
            model=chosen_model,
            effort=effort,
            access=access,
            approval_policy=approval_policy,
            workspace_path=str(workspace),
            folder_id=folder_id,
            paused=paused,
            can_create_bots=can_create_bots,
            notifications=notifications,
            reply_aloud=reply_aloud,
            created_by=created_by,
            created_at=now,
            updated_at=now,
            network=network,
        )
        event: Event | None = None
        await asyncio.to_thread(_make_workspace, workspace)
        try:
            async with open_session() as session:
                if prepare is not None:
                    await session.execute(text("BEGIN IMMEDIATE"))
                    await prepare(session, row)
                session.add(row)
                await session.flush()
                record = _record(row)
                if hub is not None:
                    event = Event(
                        type="bot.updated",
                        entity=bot_id,
                        created_at=now,
                        payload={
                            "bot_id": bot_id,
                            "name": record.name,
                            "title": record.title,
                            "runtime": record.runtime,
                            "model": record.model,
                            "access": record.access,
                            "approval_policy": record.approval_policy,
                        },
                    )
                    session.add(event)
                    hub.stage_op_result(session, record.model_dump(mode="json"))
                await session.commit()
        except Exception:
            await asyncio.to_thread(_remove_workspace, workspace)
            raise
        if hub is not None and event is not None:
            await hub.relay(event)
        return record

    async def get(self, bot_id: str) -> BotRecord:
        async with open_session() as session:
            row = await session.get(BotRow, bot_id)
            if row is None:
                raise DomainError("not_found", "bot not found")
            return _record(row)

    async def list(self) -> list[BotRecord]:
        async with open_session() as session:
            rows = list(await session.scalars(select(BotRow).order_by(BotRow.updated_at.desc())))
            return [_record(row) for row in rows]

    async def update(
        self,
        bot_id: str,
        *,
        name: str | None = None,
        title: str | None = None,
        scope: str | None = None,
        instructions: str | None = None,
        avatar: str | None = None,
        runtime: RuntimeName | None = None,
        model: str | None = None,
        effort: str | None = None,
        access: AccessName | None = None,
        approval_policy: ApprovalPolicy | None = None,
        folder_id: str | None = None,
        paused: bool | None = None,
        can_create_bots: bool | None = None,
        notifications: bool | None = None,
        reply_aloud: bool | None = None,
        network: NetworkFlag | None = None,
        computer_use: bool | None = None,
        browser_enabled: bool | None = None,
        backup_runtime: RuntimeName | None = None,
        backup_model: str | None = None,
        fields: set[str],
        prepare: Callable[[AsyncSession, BotRow], Awaitable[None]] | None = None,
    ) -> tuple[BotRecord, dict[str, object]]:
        if "access" in fields:
            await _check_access(access)
        async with open_session() as session:
            if prepare is not None:
                await session.execute(text("BEGIN IMMEDIATE"))
            row = await session.get(BotRow, bot_id)
            if row is None:
                raise DomainError("not_found", "bot not found")
            applied = _apply(
                row,
                fields,
                name=name,
                title=title,
                scope=scope,
                instructions=instructions,
                avatar=avatar,
                runtime=runtime,
                model=model,
                effort=effort,
                access=access,
                approval_policy=approval_policy,
                folder_id=folder_id,
                paused=paused,
                can_create_bots=can_create_bots,
                notifications=notifications,
                reply_aloud=reply_aloud,
                network=network,
                computer_use=computer_use,
                browser_enabled=browser_enabled,
                backup_runtime=backup_runtime,
                backup_model=backup_model,
            )
            if prepare is not None:
                await prepare(session, row)
            if applied or prepare is not None:
                row.updated_at = utcnow()
                await session.commit()
            return _record(row), applied

    async def delete(self, bot_id: str, *, purge: bool) -> str:
        from sevn.secrets.refs import remove_bot_refs

        async with open_session() as session:
            await session.execute(text("BEGIN IMMEDIATE"))
            row = await session.get(BotRow, bot_id)
            if row is None:
                raise DomainError("not_found", "bot not found")
            workspace = Path(row.workspace_path)
            agent_ids: list[str] = []
            if purge:
                agent_ids = list(
                    await session.scalars(select(AgentRow.id).where(AgentRow.bot_id == bot_id))
                )
            # Secrets have no foreign key to the bot. If the store refuses, the bot stays.
            await remove_bot_refs(session, bot_id)
            await session.execute(delete(BotRow).where(BotRow.id == bot_id))
            await session.commit()
        if purge:
            await _remove_browser(bot_id)
            await asyncio.to_thread(purge_worktrees, agent_ids, bot_id)
            await asyncio.to_thread(_remove_workspace, workspace)
        return bot_id


async def _remove_browser(bot_id: str) -> None:
    from sevn.browser.chrome import profile_dir
    from sevn.browser.lifecycle import running

    browser = running(bot_id)
    if browser is not None:
        await browser.close()
    profile = profile_dir(bot_id)
    await asyncio.to_thread(shutil.rmtree, profile, ignore_errors=True)
    log = profile.parent / f"{bot_id}.chrome.log"
    await asyncio.to_thread(log.unlink, missing_ok=True)


def _apply(
    row: BotRow,
    fields: set[str],
    *,
    name: str | None,
    title: str | None,
    scope: str | None,
    instructions: str | None,
    avatar: str | None,
    runtime: RuntimeName | None,
    model: str | None,
    effort: str | None,
    access: AccessName | None,
    approval_policy: ApprovalPolicy | None,
    folder_id: str | None,
    paused: bool | None,
    can_create_bots: bool | None,
    notifications: bool | None,
    reply_aloud: bool | None,
    network: NetworkFlag | None,
    computer_use: bool | None,
    browser_enabled: bool | None,
    backup_runtime: RuntimeName | None,
    backup_model: str | None,
) -> dict[str, object]:
    applied: dict[str, object] = {}
    if "name" in fields and name is not None:
        row.name = name
        applied["name"] = name
    if "title" in fields and title is not None:
        row.title = title
        applied["title"] = title
    if "scope" in fields and scope is not None:
        row.scope = scope
        applied["scope"] = scope
    if "instructions" in fields and instructions is not None:
        row.instructions = instructions
        applied["instructions"] = instructions
    if "avatar" in fields and avatar is not None:
        row.avatar = avatar
        applied["avatar"] = avatar
    if "runtime" in fields and runtime is not None:
        row.runtime = runtime
        applied["runtime"] = runtime
    if "model" in fields and model is not None:
        row.model = model
        applied["model"] = model
    if "effort" in fields:
        row.effort = effort
        applied["effort"] = effort
    if "access" in fields and access is not None:
        row.access = access
        applied["access"] = access
    if "approval_policy" in fields and approval_policy is not None:
        row.approval_policy = approval_policy
        applied["approval_policy"] = approval_policy
    if "folder_id" in fields:
        row.folder_id = folder_id
        applied["folder_id"] = folder_id
    if "paused" in fields and paused is not None:
        row.paused = paused
        applied["paused"] = paused
    if "can_create_bots" in fields and can_create_bots is not None:
        row.can_create_bots = can_create_bots
        applied["can_create_bots"] = can_create_bots
    if "reply_aloud" in fields and reply_aloud is not None:
        row.reply_aloud = reply_aloud
        applied["reply_aloud"] = reply_aloud
    if "notifications" in fields and notifications is not None:
        row.notifications = notifications
        applied["notifications"] = notifications
    if "network" in fields and network is not None:
        row.network = network
        applied["network"] = network
    if "computer_use" in fields and computer_use is not None:
        row.computer_use = computer_use
        applied["computer_use"] = computer_use
    if "browser_enabled" in fields and browser_enabled is not None:
        row.browser_enabled = browser_enabled
        applied["browser_enabled"] = browser_enabled
    if "backup_runtime" in fields:
        row.backup_runtime = backup_runtime
        applied["backup_runtime"] = backup_runtime
    if "backup_model" in fields:
        row.backup_model = backup_model
        applied["backup_model"] = backup_model
    if (row.backup_runtime is None) != (row.backup_model is None):
        raise DomainError("invalid_params", "Backup runtime and model must be set together")
    return applied


def _record(row: BotRow) -> BotRecord:
    return BotRecord(
        id=row.id,
        name=row.name,
        title=row.title,
        scope=row.scope,
        instructions=row.instructions,
        avatar=row.avatar,
        runtime=_runtime(row.runtime),
        backup_runtime=_runtime(row.backup_runtime) if row.backup_runtime else None,
        backup_model=row.backup_model,
        model=row.model,
        effort=row.effort,
        access=_access(row.access),
        approval_policy=_policy(row.approval_policy),
        network=_network(row.network),
        workspace_path=row.workspace_path,
        folder_id=row.folder_id,
        paused=row.paused,
        can_create_bots=row.can_create_bots,
        notifications=row.notifications,
        reply_aloud=row.reply_aloud,
        browser_enabled=row.browser_enabled,
        computer_use=row.computer_use,
        created_by=row.created_by,
        created_by_agent_id=row.created_by_agent_id,
        created_from_message_id=row.created_from_message_id,
        creation_depth=row.creation_depth,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _runtime(value: str) -> RuntimeName:
    if value in {"pydantic_ai", "claude", "codex", "opencode"} or value.startswith("acp:"):
        return value
    raise DomainError("invalid_params", "unknown runtime")


def _access(value: str) -> AccessName:
    if value == "workspace" or value == "full" or value == "isolated":
        return value
    raise DomainError("invalid_params", "unknown access")


def _policy(value: str) -> ApprovalPolicy:
    if value == "ask" or value == "auto" or value == "allow_all":
        return value
    raise DomainError("invalid_params", "unknown approval policy")


def _network(value: str) -> NetworkFlag:
    if value == "on" or value == "off":
        return value
    raise DomainError("invalid_params", "unknown network")


def _workspace(bot_id: str) -> Path:
    return (Paths.from_env().workspaces / bot_id).resolve()


def _make_workspace(path: Path) -> None:
    (path / "tasks").mkdir(parents=True, exist_ok=True)


def _remove_workspace(path: Path) -> None:
    if path.is_dir():
        shutil.rmtree(path)


def _default_model() -> str:
    from sevn.runtime.models import ECHO_ID, echo_enabled, first_catalog_id

    backend = open_backend(Settings.load(), Paths.from_env())
    for name in _PROVIDERS:
        try:
            backend.get(f"provider/{name}")
        except SecretNotFound:
            continue
        return first_catalog_id(name)
    # The e2e host has no provider key. Echo is the only model when both dev flags are on.
    if echo_enabled():
        return ECHO_ID
    return ""


async def _check_access(access: AccessName | None) -> None:
    if (
        access == "full"
        and (await asyncio.to_thread(profile.effective)).profile.level == "restricted"
    ):
        raise DomainError("over_ceiling", "full bot access requires a host above restricted")
