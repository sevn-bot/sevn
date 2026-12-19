"""Sandbox levels, command risk, and the host allow_all switch (spec §9, D13-D15)."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

from sevn.contracts.errors import ProtocolError
from sevn.contracts.methods import SandboxModeParams, SandboxModeResult
from sevn.control import audit
from sevn.domain.errors import DomainError
from sevn.domain.session import open_session
from sevn.log import logger
from sevn.paths import Paths
from sevn.protocol.registry import Ctx, method
from sevn.sandbox.bubblewrap import argv as bwrap_argv
from sevn.sandbox.isolated import argv as isolated_argv
from sevn.sandbox.paths import directory
from sevn.sandbox.risk import Risk
from sevn.sandbox.seatbelt import argv as seatbelt_argv

_CONFIRM = "I understand"
_MODE_NAME = "sandbox.mode"


def approval_required(*, access: str, policy: str, risk: Risk, host_allow_all: bool) -> bool:
    """``full`` asks unless the command is low and the policy is ``auto`` (D15)."""
    if host_allow_all or access != "full" or policy == "allow_all":
        return False
    if policy == "auto":
        return risk != "low"
    return True


def allow_all_enabled() -> bool:
    """True only when the host file says ``allow_all``. Missing means enforced."""
    path = _mode_path()
    if not path.is_file():
        return False
    return path.read_text(encoding="utf-8").strip() == "allow_all"


def shared_dir() -> Path:
    """The directory file tools already treat as shared with the workspace."""
    return (Paths.from_env().workspaces.parent / "Shared").resolve()


def workspace_argv(
    command: str | list[str],
    *,
    root: Path,
    network: bool,
    git_metadata: Path | None = None,
    include_shared: bool = True,
) -> list[str]:
    """Seatbelt on macOS, bubblewrap on Linux. Other platforms do not run the command.

    Without ``include_shared`` the command can neither write nor read Shared.
    """
    workspace = root.absolute()
    with directory(workspace):
        pass
    shared = shared_dir() if include_shared else None
    hidden = None if include_shared else shared_dir()
    if shared is not None:
        shared.mkdir(parents=True, exist_ok=True)
    if sys.platform == "darwin":
        confine = seatbelt_argv
    elif sys.platform == "linux":
        confine = bwrap_argv
    else:
        raise DomainError("invalid_params", "sandbox is unavailable")
    return confine(
        command,
        workspace=workspace,
        shared=shared,
        network=network,
        git_metadata=git_metadata,
        hidden=hidden,
    )


def isolated_command(
    command: str,
    *,
    root: Path,
    network: bool,
    git_metadata: Path | None = None,
    include_shared: bool = True,
) -> list[str]:
    """Prepare the isolated docker argv and the shared mount."""
    workspace = root.absolute()
    with directory(workspace):
        pass
    shared = shared_dir() if include_shared else None
    if shared is not None:
        shared.mkdir(parents=True, exist_ok=True)
    return isolated_argv(
        command, workspace=workspace, shared=shared, network=network, git_metadata=git_metadata
    )


@method(
    "host.set_sandbox_mode",
    params=SandboxModeParams,
    result=SandboxModeResult,
    mutating=True,
    scope="owner",
)
async def set_sandbox_mode(ctx: Ctx, params: SandboxModeParams) -> SandboxModeResult:
    """Switch the host between enforced and allow_all. The confirm phrase is exact."""
    if params.confirm != _CONFIRM:
        raise ProtocolError("confirm_required", 'confirm with "I understand"')
    await asyncio.to_thread(_write_mode, params.mode)
    async with open_session() as session:
        audit.append(session, "sandbox.mode", device_id=ctx.device_id, detail={"mode": params.mode})
        await session.commit()
    await ctx.hub.emit("audit", "host", {"mode": params.mode, "setting": "sandbox.mode"})
    logger.info("sandbox mode set to {}", params.mode)
    return SandboxModeResult(mode=params.mode)


def _mode_path() -> Path:
    return Paths.from_env().home / _MODE_NAME


def _write_mode(mode: str) -> None:
    path = _mode_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(mode + "\n", encoding="utf-8")
