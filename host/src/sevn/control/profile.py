"""Resolve host-wide permissions and the sources of their effective values."""

from __future__ import annotations

import json
import os
import tempfile
import tomllib
from pathlib import Path
from typing import Literal

from pydantic import ValidationError

from sevn.config import HostControlSettings, HostLevel, Permission, Settings
from sevn.contracts.host_control import EffectiveProfile, ProfileResult, Source
from sevn.contracts.kinds import ApprovalPolicy
from sevn.control.defaults import default_level
from sevn.domain.errors import DomainError
from sevn.paths import Paths
from sevn.sandbox.risk import Risk


def canonical_roots(roots: list[Path], home: Path, *, persisted: bool = False) -> list[Path]:
    protected = (home.resolve(), Path.home().resolve())
    result: list[Path] = []
    for path in roots:
        try:
            if not path.is_absolute():
                raise ValueError
            resolved = path.resolve(strict=True)
            if (
                not resolved.is_dir()
                or resolved == Path(resolved.anchor)
                or any(directory.is_relative_to(resolved) for directory in protected)
                or resolved.is_relative_to(protected[0])
            ):
                raise ValueError
        except (OSError, ValueError, RuntimeError) as exc:
            if persisted:
                continue
            raise DomainError(
                "invalid_params",
                "extra root must be an existing absolute directory outside the host home",
            ) from exc
        if persisted and resolved != path:
            continue
        if resolved not in result:
            result.append(resolved)
    return result


def overrides(path: Path) -> HostControlSettings:
    try:
        with path.open("rb") as file:
            return HostControlSettings.model_validate(tomllib.load(file))
    except FileNotFoundError:
        return HostControlSettings()
    except (OSError, ValidationError, tomllib.TOMLDecodeError) as exc:
        raise DomainError("invalid_params", "cannot read host control settings") from exc


def resolve(
    settings: HostControlSettings, override: HostControlSettings, home: Path
) -> ProfileResult:
    values = settings.model_dump(exclude_unset=True, exclude_none=True)
    sources: dict[str, Source] = dict.fromkeys(HostControlSettings.model_fields, "default")
    for key in values:
        sources[key] = "config"
    for key, value in override.model_dump(exclude_unset=True, exclude_none=True).items():
        values[key] = value
        sources[key] = "control.toml"
    selected = HostControlSettings.model_validate(values)
    level = selected.level or default_level()
    permission: Permission = "never" if level == "restricted" else "ask"
    profile = EffectiveProfile(
        level=level,
        packages=selected.packages or permission,
        services=selected.services or permission,
        sudo=selected.sudo or ("ask" if level == "full" else "never"),
        fs_extra_roots=canonical_roots(selected.fs_extra_roots, home, persisted=True),
        docker_socket=selected.docker_socket,
    )
    if level == "restricted":
        profile.packages = profile.services = profile.sudo = "never"
        profile.docker_socket = False
        profile.fs_extra_roots = []
    return ProfileResult(profile=profile, sources=sources)


def effective() -> ProfileResult:
    home = Paths.from_env().home
    return resolve(Settings.load().host.control, overrides(home / "control.toml"), home)


def widens(before: EffectiveProfile, after: EffectiveProfile) -> bool:
    levels = ("restricted", "standard", "full")
    policies = ("never", "ask", "allow")
    return (
        levels.index(after.level) > levels.index(before.level)
        or any(
            policies.index(new) > policies.index(old)
            for old, new in (
                (before.sudo, after.sudo),
                (before.services, after.services),
                (before.packages, after.packages),
            )
        )
        or (after.docker_socket and not before.docker_socket)
        or any(
            not any(path.is_relative_to(old) for old in before.fs_extra_roots)
            for path in after.fs_extra_roots
        )
    )


def write_overrides(path: Path, fields: HostControlSettings) -> None:
    """Publish the complete, private TOML override in one rename."""
    entries = fields.model_dump(mode="json", exclude_unset=True, exclude_none=True)
    content = "".join(
        f"{key} = {json.dumps(value, ensure_ascii=False)}\n" for key, value in entries.items()
    )
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=".control-")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as file:
            file.write(content)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def action_decision(
    *, level: HostLevel, permission: Permission, risk: Risk, bot_policy: ApprovalPolicy
) -> Literal["deny", "ask", "allow"]:
    if level == "restricted" or permission == "never":
        return "deny"
    if permission == "ask" or bot_policy == "ask" or (bot_policy == "auto" and risk != "low"):
        return "ask"
    return "allow"
