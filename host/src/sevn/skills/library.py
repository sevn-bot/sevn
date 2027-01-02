"""Discover built-in, immutable library, and read-only workspace skills."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import yaml
from sqlalchemy import select, text
from sqlalchemy.dialects.sqlite import insert

from sevn.domain.bots import BotRecord, BotService
from sevn.domain.errors import DomainError
from sevn.domain.ids import new_id
from sevn.domain.session import open_session
from sevn.log import redact_string
from sevn.paths import Paths
from sevn.sandbox.paths import directory, regular_file, write_text
from sevn.skills.spec import SkillSpec, file_hashes, read_skill, resource_path, valid_name
from sevn.store.db import utcnow
from sevn.store.models import BotSkill, Skill, SkillRevision

type Source = Literal["builtin", "library", "workspace"]


@dataclass(frozen=True)
class Revision:
    name: str
    revision: str
    path: Path
    sha256: str


@dataclass(frozen=True)
class Entry:
    spec: SkillSpec
    source: Source
    path: Path
    revision: str
    enabled: bool = False

    @property
    def problem(self) -> str | None:
        return self.spec.problem


def builtin_root() -> Path:
    bundled = Path(__file__).resolve().parents[1] / "_skills"
    return bundled if bundled.is_dir() else Path(__file__).resolve().parents[4] / "skills"


def _entries(root: Path, source: Source) -> list[Entry]:
    if not root.is_dir() or root.is_symlink():
        return []
    entries: list[Entry] = []
    for path in sorted(root.iterdir()):
        if path.is_dir() and (path / "SKILL.md").exists():
            spec = read_skill(path)
            try:
                revision = _digest(path) if spec.problem is None else ""
            except (OSError, ValueError):
                revision = ""
                spec.problem = "cannot read skill files"
            entries.append(Entry(spec, source, path, revision))
    return entries


def _digest(root: Path) -> str:
    return hashlib.sha256(json.dumps(file_hashes(root), sort_keys=True).encode()).hexdigest()


def _write_revision(
    path: Path,
    name: str,
    description: str,
    body: str,
    files: Mapping[str, str] | None,
    prior: Path | None,
) -> str:
    if not valid_name(name) or not description.strip() or len(description) > 1024:
        raise DomainError("invalid_params", "invalid skill name or description")
    try:
        with directory(path.parent, create=True) as parent:
            os.mkdir(path.name, mode=0o700, dir_fd=parent)
        if prior is not None:
            for relative in file_hashes(prior):
                if relative == "SKILL.md":
                    continue
                target = path / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(prior / relative, target)
        for relative, value in (files or {}).items():
            target = path / resource_path(relative)
            write_text(target, redact_string(value))
        frontmatter = yaml.safe_dump(
            {"name": name, "description": redact_string(description)},
            allow_unicode=True,
            sort_keys=False,
        )
        write_text(path / "SKILL.md", f"---\n{frontmatter}---\n{redact_string(body)}\n")
        spec = read_skill(path, expected_name=name)
        if spec.problem is not None:
            raise DomainError("invalid_params", spec.problem)
        return _digest(path)
    except (ValueError, OSError) as exc:
        raise DomainError("invalid_params", "cannot write skill revision") from exc


class SkillLibrary:
    def __init__(self, *, root: Path | None = None) -> None:
        self.root = (root or Paths.from_env().workspaces.parent / "Skills").resolve()

    async def create(
        self, name: str, description: str, body: str, *, files: Mapping[str, str] | None = None
    ) -> Revision:
        return await self._write(name, description, body, files=files, expected_revision=None)

    async def revise(
        self,
        name: str,
        *,
        expected_revision: str,
        body: str,
        description: str | None = None,
        files: Mapping[str, str] | None = None,
    ) -> Revision:
        return await self._write(
            name, description, body, files=files, expected_revision=expected_revision
        )

    async def _write(
        self,
        name: str,
        description: str | None,
        body: str,
        *,
        files: Mapping[str, str] | None,
        expected_revision: str | None,
    ) -> Revision:
        if not valid_name(name):
            raise DomainError("invalid_params", "invalid skill name")
        revision = new_id("rev_")
        path = self.root / name / revision
        try:
            async with open_session() as session:
                await session.execute(text("BEGIN IMMEDIATE"))
                record = await session.get(Skill, name)
                current = record.current_revision if record is not None else None
                if current != expected_revision:
                    raise DomainError("revision_conflict", "skill revision has changed")
                prior = self.root / name / current if current is not None else None
                if description is None and prior is not None:
                    spec = await asyncio.to_thread(read_skill, prior, expected_name=name)
                    description = spec.description if spec.problem is None else ""
                writing = asyncio.create_task(
                    asyncio.to_thread(
                        _write_revision, path, name, description or "", body, files, prior
                    )
                )
                try:
                    sha = await asyncio.shield(writing)
                except asyncio.CancelledError:
                    await writing
                    raise
                if record is None:
                    session.add(Skill(name=name, current_revision=revision))
                    await session.flush()
                else:
                    record.current_revision = revision
                session.add(
                    SkillRevision(name=name, revision=revision, sha256=sha, created_at=utcnow())
                )
                await session.commit()
        except BaseException:
            await asyncio.to_thread(shutil.rmtree, path, ignore_errors=True)
            raise
        return Revision(name=name, revision=revision, path=path, sha256=sha)

    async def entries(self, bot: BotRecord) -> list[Entry]:
        async with open_session() as session:
            revisions = list(await session.scalars(select(Skill)))
            settings = {
                row.name: row
                for row in await session.scalars(select(BotSkill).where(BotSkill.bot_id == bot.id))
            }

        def discover() -> list[Entry]:
            found = {entry.spec.name: entry for entry in _entries(builtin_root(), "builtin")}
            for item in revisions:
                setting = settings.get(item.name)
                revision = (setting.pinned_revision if setting is not None else None) or (
                    item.current_revision
                )
                path = self.root / item.name / revision
                spec = read_skill(path, expected_name=item.name)
                found.setdefault(item.name, Entry(spec, "library", path, revision))
            workspace = Path(bot.workspace_path)
            for root in (workspace / ".agents/skills", workspace / ".claude/skills"):
                for entry in _entries(root, "workspace"):
                    found.setdefault(entry.spec.name, entry)
            return [
                Entry(
                    entry.spec,
                    entry.source,
                    entry.path,
                    entry.revision,
                    enabled=name in settings and settings[name].enabled,
                )
                for name, entry in sorted(found.items())
            ]

        return await asyncio.to_thread(discover)

    async def enable(
        self, bot_id: str, name: str, on: bool, *, pinned_revision: str | None = None
    ) -> None:
        bot = await BotService().get(bot_id)
        entry = next((entry for entry in await self.entries(bot) if entry.spec.name == name), None)
        if entry is None and on:
            raise DomainError("not_found", "skill not found")
        if entry is not None and entry.problem is not None and on:
            raise DomainError("invalid_params", entry.problem)
        async with open_session() as session:
            if (
                pinned_revision is not None
                and await session.get(SkillRevision, (name, pinned_revision)) is None
            ):
                raise DomainError("not_found", "skill revision not found")
            statement = insert(BotSkill).values(
                bot_id=bot_id,
                name=name,
                enabled=on,
                pinned_revision=pinned_revision,
            )
            changes: dict[str, object] = {"enabled": on}
            if pinned_revision is not None:
                changes["pinned_revision"] = pinned_revision
            await session.execute(
                statement.on_conflict_do_update(
                    index_elements=[BotSkill.bot_id, BotSkill.name],
                    set_=changes,
                )
            )
            await session.commit()

    async def read_file(self, bot: BotRecord, name: str, path: str) -> str:
        entry = next((item for item in await self.entries(bot) if item.spec.name == name), None)
        if entry is None or not entry.enabled or entry.problem is not None:
            raise DomainError("not_found", "skill not available")

        def read() -> str:
            try:
                relative = resource_path(path)
            except ValueError as exc:
                raise DomainError("invalid_params", "invalid skill resource path") from exc
            with regular_file(entry.path / relative) as descriptor:
                with os.fdopen(os.dup(descriptor), encoding="utf-8") as file:
                    value = file.read(128 * 1024 + 1)
            if len(value) > 128 * 1024:
                raise DomainError("invalid_params", "skill resource exceeds the size limit")
            return redact_string(value)

        return await asyncio.to_thread(read)
