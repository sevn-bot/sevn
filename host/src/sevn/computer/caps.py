"""What this host can do with computer use, for ``welcome.caps`` and doctor (plan 0060 D13)."""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping

from sevn.config import Settings
from sevn.errors import ConfigError

CAP = "computer_use"
WAYLAND_PARTIAL = "computer_use:wayland=partial"


def host_platform() -> str:
    """``sys.platform``, in one place so a test can stand in another host."""
    return sys.platform


def wayland_session(environ: Mapping[str, str]) -> bool:
    """True when the session in ``environ`` is Wayland."""
    if environ.get("XDG_SESSION_TYPE", "").strip().lower() == "wayland":
        return True
    return environ.get("WAYLAND_DISPLAY", "").strip() != ""


def wayland_partial(platform: str, environ: Mapping[str, str]) -> bool:
    """Cua Driver reaches only X11 and XWayland windows on a Linux Wayland session."""
    return platform.startswith("linux") and wayland_session(environ)


def host_wayland_partial() -> bool:
    return wayland_partial(host_platform(), os.environ)


def computer_use_caps(*, enabled: bool, platform: str, environ: Mapping[str, str]) -> list[str]:
    """The ``welcome.caps`` entries; nothing while the host switch is off."""
    if not enabled:
        return []
    return [CAP, WAYLAND_PARTIAL] if wayland_partial(platform, environ) else [CAP]


def host_caps() -> list[str]:
    """This host's entries, read from its configuration now (blocking)."""
    try:
        enabled = Settings.load().computer_use.enabled
    except ConfigError:
        return []
    return computer_use_caps(enabled=enabled, platform=host_platform(), environ=os.environ)
