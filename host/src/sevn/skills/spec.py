"""Read and validate an Agent Skills directory without following symlinks."""

from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Mapping
from pathlib import Path, PurePosixPath
from typing import cast

import yaml
from pydantic import BaseModel

from sevn.domain.errors import DomainError
from sevn.sandbox.paths import regular_file

_NAME = re.compile(r"[a-z0-9-]{1,64}")
_MAX_SKILL = 128 * 1024
_MAX_FILE = 8 * 1024 * 1024
_RESOURCE_DIRS = {"scripts", "references", "assets"}


class SkillSpec(BaseModel):
    name: str
    description: str = ""
    version: str | None = None
    body: str = ""
    problem: str | None = None


def valid_name(name: str) -> bool:
    return _NAME.fullmatch(name) is not None


def read_skill(path: Path, *, expected_name: str | None = None) -> SkillSpec:
    source = path / "SKILL.md"
    name = expected_name or path.name
    if not valid_name(name):
        return SkillSpec(name=name, problem="invalid skill folder name")
    if path.is_symlink() or source.is_symlink():
        return SkillSpec(name=name, problem="skill symlinks are not supported")
    try:
        with regular_file(source.absolute()) as descriptor:
            if os.fstat(descriptor).st_size > _MAX_SKILL:
                return SkillSpec(name=name, problem="SKILL.md exceeds the size limit")
            with os.fdopen(os.dup(descriptor), encoding="utf-8") as file:
                opening, frontmatter, body = file.read(_MAX_SKILL + 1).split("---\n", 2)
        if opening or len(frontmatter) > 8192:
            return SkillSpec(name=name, problem="invalid skill frontmatter")
        loaded: object = yaml.safe_load(frontmatter)
    except (OSError, DomainError, UnicodeError, ValueError, yaml.YAMLError):
        return SkillSpec(name=name, problem="unreadable skill frontmatter")
    if not isinstance(loaded, dict):
        return SkillSpec(name=name, problem="skill frontmatter must be a mapping")
    data = cast("Mapping[object, object]", loaded)
    if data.get("name") != name:
        return SkillSpec(name=name, problem="skill name must match its folder")
    description = data.get("description")
    if not isinstance(description, str) or not description.strip() or len(description) > 1024:
        return SkillSpec(name=name, problem="skill description must have 1 to 1,024 characters")
    version = data.get("version")
    return SkillSpec(
        name=name,
        description=description,
        version=version if isinstance(version, str) else None,
        body=body.strip(),
    )


def resource_path(raw: str) -> PurePosixPath:
    candidate = PurePosixPath(raw)
    if (
        candidate.is_absolute()
        or "\\" in raw
        or len(candidate.parts) < 2
        or candidate.parts[0] not in _RESOURCE_DIRS
        or ".." in candidate.parts
    ):
        raise ValueError("invalid skill resource path")
    return candidate


def file_hashes(root: Path) -> dict[str, str]:
    if root.is_symlink():
        raise ValueError("skill symlinks are not supported")
    found: dict[str, str] = {}
    files = [root / "SKILL.md"]
    for folder in sorted(_RESOURCE_DIRS):
        base = root / folder
        if base.is_symlink():
            raise ValueError("skill symlinks are not supported")
        files.extend(sorted(base.rglob("*")))
    for path in files:
        if path.is_symlink():
            raise ValueError("skill symlinks are not supported")
        if path.is_file():
            if path.stat().st_size > _MAX_FILE:
                raise ValueError("skill file exceeds the size limit")
            relative = path.relative_to(root).as_posix()
            found[relative] = hashlib.sha256(path.read_bytes()).hexdigest()
    return found
