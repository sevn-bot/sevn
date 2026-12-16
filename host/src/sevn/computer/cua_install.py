"""Install the pinned Cua Driver and find the copy the host runs (plan 0060 D8).

The pins live in ``cua_pins.json``. A download is hashed before anything is extracted, and
extraction refuses any member or link that could leave the install directory; both run in
the CLI-runtime installer (:func:`sevn.runtime.installs.install_tree`). Nothing here runs a
vendor install script.
"""

from __future__ import annotations

import asyncio
import os
import platform as host
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import Final, Literal

from pydantic import BaseModel, ConfigDict, Field

from sevn.computer.errors import ComputerCode, ComputerError
from sevn.config import Settings
from sevn.runtime.errors import InstallError
from sevn.runtime.installs import PlatformPin, install_tree, runtimes_root

NAME: Final = "cua-driver"
# macOS runs the copy inside the app bundle: its Accessibility and Screen Recording grants
# belong to the bundle's signed identity.
_APP_BINARY: Final = "CuaDriver.app/Contents/MacOS/cua-driver"
_ARCHES: Final[dict[str, str]] = {
    "arm64": "arm64",
    "aarch64": "arm64",
    "x86_64": "x64",
    "amd64": "x64",
}
_CODES: Final[dict[str, ComputerCode]] = {
    "checksum_mismatch": "checksum_mismatch",
    "unsafe_archive": "invalid_archive",
    "download_failed": "download_failed",
}


class CuaAsset(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class CuaPins(BaseModel):
    """One pinned Cua Driver release."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    version: str = Field(pattern=r"^[0-9A-Za-z][0-9A-Za-z._+-]*$")
    tag: str
    base_url: str
    assets: dict[str, CuaAsset]


@dataclass(frozen=True, slots=True)
class Driver:
    """The Cua Driver the host runs: the owner's own copy, or the managed one."""

    path: Path
    source: Literal["user", "managed"]


def load_pins() -> CuaPins:
    """The pins shipped in the package."""
    text = resources.files("sevn.computer").joinpath("cua_pins.json").read_text(encoding="utf-8")
    return CuaPins.model_validate_json(text)


def platform_key(*, system: str | None = None, machine: str | None = None) -> str:
    """The pin key for an OS and CPU, this host's by default."""
    name = host.system() if system is None else system
    arch = host.machine() if machine is None else machine
    os_key = {"Darwin": "darwin", "Linux": "linux"}.get(name)
    arch_key = _ARCHES.get(arch.lower())
    if os_key is None or arch_key is None:
        raise ComputerError(
            "unsupported_platform", f"Cua Driver has no pinned build for {name} {arch}"
        )
    return f"{os_key}-{arch_key}"


async def install(*, pins: CuaPins | None = None, platform: str | None = None) -> Path:
    """Install the pinned driver and return its executable; a no-op when it is there."""
    return await asyncio.to_thread(_install, pins or load_pins(), platform or platform_key())


def _install(pins: CuaPins, platform: str) -> Path:
    asset = pins.assets.get(platform)
    if asset is None:
        raise ComputerError("unsupported_platform", f"Cua Driver has no pin for {platform}")
    mac = platform.startswith("darwin")
    pin = PlatformPin(
        url=f"{pins.base_url.rstrip('/')}/{asset.name}",
        sha256=asset.sha256,
        binary=_APP_BINARY if mac else NAME,
        format="tar.gz",
        strip_components=1 if mac else 0,
    )
    try:
        tree = install_tree(runtimes_root(), NAME, pins.version, pin)
    except InstallError as exc:
        raise ComputerError(_CODES.get(exc.code, "install_failed"), exc.message) from exc
    found = _entry(tree)
    if found is None:
        raise ComputerError("install_failed", f"the installed Cua Driver in {tree} cannot run")
    return found


def resolve_driver(settings: Settings) -> Driver | None:
    """``computer.cua_path`` when set (and never another copy), else the managed install."""
    configured = settings.computer.cua_path
    if configured is not None:
        path = configured.expanduser()
        return Driver(path, "user") if _runs(path) else None
    managed = _entry(runtimes_root(settings) / NAME / load_pins().version)
    return None if managed is None else Driver(managed, "managed")


def missing_message(settings: Settings) -> str:
    configured = settings.computer.cua_path
    if configured is not None:
        return f"computer.cua_path is set to {configured}, but there is no executable there"
    return "Cua Driver is not installed; the host owner can run: sevn computer install"


def _entry(tree: Path) -> Path | None:
    return next((path for path in (tree / _APP_BINARY, tree / NAME) if _runs(path)), None)


def _runs(path: Path) -> bool:
    return path.is_absolute() and path.is_file() and os.access(path, os.X_OK)
