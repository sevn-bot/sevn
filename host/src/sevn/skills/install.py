"""Install enabled skills into owned CLI paths, preserving user edits."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from sevn.domain.bots import BotRecord
from sevn.sandbox.paths import directory
from sevn.skills.library import Entry, SkillLibrary
from sevn.skills.spec import file_hashes, valid_name


@dataclass(frozen=True)
class Finding:
    name: str
    problem: str


_locks: dict[str, asyncio.Lock] = {}


def _mapping(value: object) -> dict[str, object]:
    return cast("dict[str, object]", value) if isinstance(value, dict) else {}


def _read_lock(path: Path) -> dict[str, object]:
    if not path.exists():
        return {}
    if path.is_symlink() or path.stat().st_size > 1024 * 1024:
        raise ValueError("invalid skill lock")
    return _mapping(json.loads(path.read_text(encoding="utf-8")))


def _write_lock(path: Path, ledger: dict[str, object]) -> None:
    with directory(path.parent, create=True):
        descriptor, name = tempfile.mkstemp(prefix=".skills-lock-", dir=path.parent)
        temporary = Path(name)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as file:
                json.dump(ledger, file, indent=2, sort_keys=True)
                file.write("\n")
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def _owned(path: Path, expected: dict[str, object]) -> bool:
    if path.is_symlink() or not path.is_dir():
        return False
    try:
        children = tuple(path.rglob("*"))
        return not any(child.is_symlink() for child in children) and (
            {child.relative_to(path).as_posix() for child in children if child.is_file()}
            == set(expected)
            and file_hashes(path) == expected
        )
    except (OSError, ValueError):
        return False


def _safe_copy(
    src: Path, destination: Path, hashes: dict[str, str], expected: dict[str, object]
) -> bool:
    with directory(destination.parent, create=True):
        pass
    with tempfile.TemporaryDirectory(prefix=".install-", dir=destination.parent) as temp:
        old = Path(temp) / "old"
        new = Path(temp) / "new"
        new.mkdir()
        for relative in hashes:
            target = new / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src / relative, target, follow_symlinks=False)
        if file_hashes(new) != hashes:
            return False
        if destination.exists():
            destination.rename(old)
            if not _owned(old, expected):
                old.rename(destination)
                return False
        try:
            new.rename(destination)
        except OSError:
            if old.exists():
                old.rename(destination)
            raise
    return True


def _park(destination: Path, off: Path, channel: str, expected: dict[str, object]) -> bool:
    parked = off / destination.name
    if parked.exists() or parked.is_symlink():
        parked = off / channel / destination.name
    if parked.exists() or parked.is_symlink():
        return False
    if not _owned(destination, expected):
        return False
    with directory(parked.parent, create=True):
        destination.rename(parked)
    return True


def _install(workspace: Path, channel: str, listed: list[Entry]) -> list[Finding]:
    if not listed and not (workspace / ".sevn/skills.lock").is_file():
        return []
    lock = workspace / ".sevn/skills.lock"
    ledger = _read_lock(lock)
    ready = {item.spec.name: item for item in listed}
    findings: list[Finding] = []
    for name in sorted(ready.keys() | ledger.keys()):
        if not valid_name(name):
            continue
        entry = ready.get(name)
        record = _mapping(ledger.get(name))
        copies = _mapping(record.get("copies"))
        previous = _mapping(copies.get(channel))
        expected = _mapping(previous.get("files"))
        destination = workspace / channel / "skills" / name
        should_copy = entry is not None and entry.enabled and entry.problem is None
        if not should_copy and not previous:
            continue
        if destination.is_symlink() or (
            destination.exists() and (not previous or not _owned(destination, expected))
        ):
            if not (
                entry is not None and entry.source == "workspace" and entry.path == destination
            ):
                findings.append(Finding(name, "locally modified"))
            continue
        if not should_copy or entry is None:
            if destination.exists() and not _park(
                destination, workspace / ".sevn/skills.off", channel, expected
            ):
                findings.append(Finding(name, "locally modified"))
                continue
            copies.pop(channel, None)
        else:
            hashes = file_hashes(entry.path)
            if destination.exists() and hashes == expected:
                copies[channel] = {"revision": entry.revision, "files": hashes}
            elif not hashes or not _safe_copy(entry.path, destination, hashes, expected):
                findings.append(Finding(name, "locally modified"))
                continue
            copies[channel] = {"revision": entry.revision, "files": hashes}
        if copies:
            ledger[name] = {**_mapping(next(iter(copies.values()))), "copies": copies}
        else:
            ledger.pop(name, None)
    if ledger or lock.exists():
        _write_lock(lock, ledger)
    return findings


async def install_skills(bot: BotRecord, runtime: str) -> list[Finding]:
    if runtime == "pydantic_ai":
        return []
    channel = ".claude" if runtime == "claude" else ".agents"
    lock = _locks.setdefault(bot.workspace_path, asyncio.Lock())
    async with lock:
        listed = await SkillLibrary().entries(bot)
        workspace = Path(bot.workspace_path)
        writing = asyncio.create_task(asyncio.to_thread(_install, workspace, channel, listed))
        try:
            return await asyncio.shield(writing)
        except asyncio.CancelledError:
            await writing
            raise
