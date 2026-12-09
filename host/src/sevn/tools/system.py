"""Owner-approved package and user service operations with fixed command shapes."""

from __future__ import annotations

import asyncio
import os
import platform
import re
import shutil
import stat
import sys
from pathlib import Path
from typing import Literal, get_args

from pydantic_ai import ApprovalRequired, RunContext

from sevn.config import Permission
from sevn.contracts.host_control import EffectiveProfile
from sevn.control import audit, operations, profile
from sevn.domain.bots import BotRecord, BotService
from sevn.domain.errors import DomainError
from sevn.domain.session import open_session
from sevn.paths import Paths
from sevn.sandbox.env import child_env
from sevn.sandbox.paths import directory
from sevn.sandbox.policy import workspace_argv
from sevn.tools.registry import TurnDeps, register_toolset
from sevn.tools.shell import ProcessResult, ShellResult, run_process, tool_output

type PackageManager = Literal[
    "brew", "pip", "uv", "cargo", "npm", "flatpak", "apt", "pacman", "dnf"
]
type ServiceAction = Literal["status", "start", "stop", "restart", "enable", "disable"]

_SYSTEM_PACKAGES = frozenset({"apt", "pacman", "dnf"})
_WORKSPACE_PACKAGES = frozenset({"pip", "uv", "cargo", "npm"})
_PACKAGE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9+._@-]{0,127}\Z")
_SERVICE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.@-]{0,127}\Z")


def package_command(
    manager: PackageManager, packages: list[str], *, prefix: Path | None = None
) -> list[str]:
    if not 1 <= len(packages) <= 20 or any(not _PACKAGE_NAME.fullmatch(p) for p in packages):
        raise DomainError("invalid_params", "one to twenty registry package names are required")
    if manager == "uv" and len(packages) != 1:
        raise DomainError("invalid_params", "uv installs one package per call")
    local = str(prefix if prefix is not None else Path.home() / ".local")
    flags: dict[PackageManager, list[str]] = {
        "brew": ["install"],
        "pip": ["install", "--user", "--disable-pip-version-check", "--no-input"],
        "uv": ["tool", "install"],
        "cargo": ["install", "--root", local],
        "npm": ["install", "--global", "--prefix", local, "--ignore-scripts"],
        "flatpak": ["install", "--user", "--noninteractive", "flathub"],
        "apt": ["install", "--assume-yes"],
        "pacman": ["-S", "--noconfirm"],
        "dnf": ["install", "--assumeyes"],
    }
    return [manager, *flags[manager], *packages]


def service_command(*, platform: str, action: ServiceAction, name: str, system: bool) -> list[str]:
    if not _SERVICE_NAME.fullmatch(name):
        raise DomainError("invalid_params", "a named service is required")
    if platform == "linux":
        unit = name if name.endswith(".service") else f"{name}.service"
        return ["systemctl", "--system" if system else "--user", "--no-pager", action, unit]
    if platform != "darwin":
        raise DomainError("invalid_params", "service manager is unavailable")
    domain = "system" if system else f"gui/{os.getuid()}"
    selector = f"{domain}/{name}"
    verbs: dict[ServiceAction, list[str]] = {
        "status": ["print"],
        "start": ["kickstart"],
        "stop": ["kill", "SIGTERM"],
        "restart": ["kickstart", "-k"],
        "enable": ["enable"],
        "disable": ["disable"],
    }
    return ["launchctl", *verbs[action], selector]


def _visibility(_bot: BotRecord) -> bool:
    return profile.effective().profile.level != "restricted"


def _manager(name: str, path: str) -> str:
    found = shutil.which(name, path=path)
    if found is None:
        raise DomainError("not_found", "the requested manager is unavailable")
    try:
        binary = Path(found).resolve(strict=True)
        for directory in (binary, *binary.parents):
            info = directory.stat()
            if info.st_uid not in (0, os.getuid()) or info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
                raise OSError
        if not binary.is_file():
            raise OSError
    except OSError as exc:
        raise DomainError("over_ceiling", "the requested manager path is not trusted") from exc
    return str(binary)


def _environment() -> dict[str, str]:
    env = child_env()
    home = Path.home()
    entries = (
        "/usr/bin",
        "/bin",
        "/usr/sbin",
        "/sbin",
        "/usr/local/bin",
        "/opt/homebrew/bin",
        str(home / ".local/bin"),
        str(home / ".cargo/bin"),
    )
    paths = Paths.from_env()
    protected = (paths.home.resolve(), paths.workspaces.resolve())
    env["PATH"] = os.pathsep.join(
        entry
        for entry in entries
        if not any(Path(entry).resolve().is_relative_to(root) for root in protected)
    )
    return env


def _permission(selected: EffectiveProfile, field: operations.Field) -> Permission:
    return selected.packages if field == "packages" else selected.services


def _privileged(sudo: Permission) -> None:
    if sudo == "never":
        raise DomainError("sudo_disabled", 'set host.control.sudo to "ask" to permit sudo')
    raise DomainError("sudo_unavailable", "the private host sudo broker is unavailable")


def _package_home(bot_id: str) -> Path:
    return Paths.from_env().home / "packages" / bot_id


def _make_package_home(path: Path) -> None:
    with directory(path, create=True):
        pass


async def _run(argv: list[str], cwd: Path, env: dict[str, str]) -> ProcessResult:
    command = await asyncio.to_thread(
        workspace_argv, argv, root=cwd, network=True, include_shared=False
    )
    return await run_process(command, cwd, env)


async def _record(deps: TurnDeps, action: str, outcome: str, detail: dict[str, str]) -> None:
    async with open_session() as session:
        audit.append(
            session,
            action,
            actor="bot",
            bot_id=deps.bot_id,
            device_id=None,
            outcome=outcome,
            detail=detail,
        )
        await session.commit()


async def _dispatch(
    deps: TurnDeps,
    argv: list[str],
    *,
    field: operations.Field,
    privileged: bool,
    approved: bool,
) -> str:
    action = "system.install" if field == "packages" else "system.service"
    detail = {"manager": argv[0], "approval": "approved" if approved else "required"}
    try:
        async with operations.lock:
            selected = (await asyncio.to_thread(profile.effective)).profile
            bot = await BotService().get(deps.bot_id)
            decision = profile.action_decision(
                level=selected.level,
                permission=_permission(selected, field),
                risk="high" if privileged else "medium",
                bot_policy=bot.approval_policy,
            )
            if decision == "deny":
                raise DomainError("over_ceiling", f"host.control.{field} is set to never")
            if privileged:
                _privileged(selected.sudo)
            if field == "packages" and argv[0] not in _WORKSPACE_PACKAGES:
                raise DomainError("over_ceiling", "this manager needs an unavailable host broker")
            if os.geteuid() == 0:
                raise DomainError("over_ceiling", "system tools require an unprivileged host user")
            if not approved:
                raise ApprovalRequired()
            cwd = _package_home(bot.id) if field == "packages" else Paths.from_env().home
            if field == "packages":
                await asyncio.to_thread(_make_package_home, cwd)
            env = _environment()
            executable = await asyncio.to_thread(_manager, argv[0], env["PATH"])
            task = operations.start(field, _execute([executable, *argv[1:]], cwd, env, field))
        result = await task
    except ApprovalRequired:
        await _record(deps, action, "waiting", detail)
        raise
    except DomainError as exc:
        await _record(deps, action, "denied", {**detail, "code": exc.code})
        raise
    except asyncio.CancelledError:
        await _record(deps, action, "cancelled", detail)
        current = asyncio.current_task()
        if current is not None and current.cancelling():
            raise
        return "over_ceiling: the host profile stopped this operation"
    except OSError:
        await _record(deps, action, "failed", detail)
        raise DomainError("over_ceiling", "the manager could not be started") from None
    outcome = "ok" if result.returncode == 0 else "failed"
    await _record(deps, action, outcome, {**detail, "exit_code": str(result.returncode)})
    return tool_output(
        ShellResult(
            executed=True,
            risk="medium",
            pending_id=None,
            returncode=result.returncode,
            stdout="",
            stderr="",
            timed_out=result.timed_out,
            truncated=result.truncated,
        )
    )


async def _execute(
    argv: list[str], cwd: Path, env: dict[str, str], field: operations.Field
) -> ProcessResult:
    if field == "services":
        env["XDG_RUNTIME_DIR"] = f"/run/user/{os.getuid()}"
        return await run_process(argv, cwd, env)
    base = cwd
    env.update(
        HOME=str(base),
        PYTHONUSERBASE=str(base),
        UV_TOOL_DIR=str(base / "uv-tools"),
        UV_TOOL_BIN_DIR=str(base / "bin"),
        XDG_CACHE_HOME=str(base / "cache"),
        XDG_CONFIG_HOME=str(base / "config"),
        CARGO_HOME=str(base / "cargo"),
        NPM_CONFIG_USERCONFIG=os.devnull,
        PIP_CONFIG_FILE=os.devnull,
        TMPDIR=str(cwd),
    )
    return await _run(argv, cwd, env)


async def install(
    deps: TurnDeps, manager: PackageManager, packages: list[str], *, approved: bool
) -> str:
    argv = package_command(manager, packages, prefix=_package_home(deps.bot_id))
    return await _dispatch(
        deps, argv, field="packages", privileged=manager in _SYSTEM_PACKAGES, approved=approved
    )


def toolset(deps: TurnDeps) -> dict[str, object]:
    async def info() -> dict[str, object]:
        """Report host OS, available package managers and effective host controls."""
        selected = (await asyncio.to_thread(profile.effective)).profile
        if selected.level == "restricted":
            raise DomainError("over_ceiling", "system tools are unavailable on a restricted host")
        managers = [
            name
            for name in get_args(PackageManager.__value__)
            if shutil.which(name, path=_environment()["PATH"]) is not None
        ]
        await _record(deps, "system.info", "ok", {})
        return {
            "os": sys.platform,
            "arch": platform.machine(),
            "managers": managers,
            "service_manager": {"darwin": "launchctl", "linux": "systemctl"}.get(sys.platform),
            "profile": selected.model_dump(mode="json", exclude={"fs_extra_roots"}),
        }

    async def install_tool(
        ctx: RunContext[None], manager: PackageManager, packages: list[str]
    ) -> str:
        """Install named registry packages in this bot's managed directory after approval."""
        try:
            return await install(deps, manager, packages, approved=ctx.tool_call_approved)
        except DomainError as exc:
            return f"{exc.code}: {exc.message}"

    async def service_tool(ctx: RunContext[None], action: ServiceAction, name: str) -> str:
        """Ask the owner to run an action on a named user service."""
        try:
            argv = service_command(platform=sys.platform, action=action, name=name, system=False)
            return await _dispatch(
                deps, argv, field="services", privileged=False, approved=ctx.tool_call_approved
            )
        except DomainError as exc:
            return f"{exc.code}: {exc.message}"

    return {"system.info": info, "system.install": install_tool, "system.service": service_tool}


register_toolset(
    "system",
    toolset,
    {"system.info"},
    condition=_visibility,
    contextual={"system.install", "system.service"},
)
