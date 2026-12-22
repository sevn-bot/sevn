"""Chrome discovery, per-bot profiles and launch arguments (plan 0060 D2, D13).

Each bot gets one persistent profile at ``$SEVN_HOME/browser/<bot_id>/``. The
DevTools endpoint is a pipe (``--remote-debugging-pipe``, preferred) or an
ephemeral port bound to 127.0.0.1; never another interface.
"""

from __future__ import annotations

import re
import shutil
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Final, Literal

from sevn.browser.errors import BrowserError
from sevn.config import Settings
from sevn.paths import Paths

type Transport = Literal["pipe", "port"]

_BOT_ID: Final[re.Pattern[str]] = re.compile(r"[A-Za-z0-9_-]{1,128}")
# Fixed flags for a bot-owned profile: no first-run UI, no sync or background
# services, and no site-isolation or remote-origin relaxations.
_BASE_ARGS: Final[tuple[str, ...]] = (
    "--no-first-run",
    "--no-default-browser-check",
    "--no-service-autorun",
    "--no-pings",
    "--disable-sync",
    "--disable-background-networking",
    "--disable-component-update",
    "--disable-default-apps",
    "--disable-breakpad",
    "--disable-session-crashed-bubble",
    "--disable-search-engine-choice-screen",
    "--disable-blink-features=AutomationControlled",
    "--homepage=about:blank",
)
_MAC_APPS: Final[tuple[str, ...]] = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
)
_PATH_NAMES: Final[tuple[str, ...]] = (
    "google-chrome-stable",
    "google-chrome",
    "chrome",
    "chromium",
    "chromium-browser",
    "brave-browser",
    "brave",
)


def profile_dir(bot_id: str) -> Path:
    """The bot's dedicated Chrome profile under ``$SEVN_HOME/browser/``."""
    if not _BOT_ID.fullmatch(bot_id):
        raise BrowserError("invalid_params", "a bot id of letters, digits, _ or - is required")
    return Paths.from_env().home / "browser" / bot_id


def resolve_headless(configured: bool | None, *, platform: str, environ: Mapping[str, str]) -> bool:
    """Visible on a Mac or a Linux desktop session; headless without a display (D2)."""
    if configured is not None:
        return configured
    if platform.startswith("linux"):
        return not (environ.get("DISPLAY") or environ.get("WAYLAND_DISPLAY"))
    return False


def chrome_args(
    *,
    profile: Path,
    transport: Transport,
    headless: bool,
    environ: Mapping[str, str],
    platform: str,
) -> list[str]:
    """Command-line flags for a bot's Chrome (without the executable)."""
    args = [f"--user-data-dir={profile}", *_BASE_ARGS]
    if transport == "pipe":
        args.append("--remote-debugging-pipe")
    else:
        args.extend(["--remote-debugging-port=0", "--remote-debugging-address=127.0.0.1"])
    if platform == "darwin":
        # A bot profile must never prompt for the login keychain.
        args.append("--use-mock-keychain")
    elif platform.startswith("linux"):
        args.extend(["--password-store=basic", "--disable-dev-shm-usage"])
        # D13: a visible browser on a Wayland session runs natively when it can.
        if not headless and environ.get("WAYLAND_DISPLAY"):
            args.append("--ozone-platform=wayland")
    if headless:
        args.extend(["--headless", "--hide-scrollbars", "--mute-audio"])
    return args


def resolve_chrome_executable(settings: Settings) -> Path | None:
    """The configured ``browser.chrome_path``, else an installed Chrome or Chromium."""
    configured = settings.browser.chrome_path
    if configured is not None:
        return configured.expanduser()
    if sys.platform == "darwin":
        for candidate in _MAC_APPS:
            path = Path(candidate)
            if path.is_file():
                return path
    for name in _PATH_NAMES:
        found = shutil.which(name)
        if found:
            return Path(found)
    return None


__all__ = [
    "Transport",
    "chrome_args",
    "profile_dir",
    "resolve_chrome_executable",
    "resolve_headless",
]
