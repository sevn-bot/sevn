"""Find a Chromium for the browser engine tests (plan 0060, never the network).

Order: ``SEVN_CHROME_PATH``, then the Playwright-installed Chromium
(``playwright install chromium``; CI runs it with ``--with-deps``). The full
"Chrome for Testing" build comes first because it supports both headless and
``--remote-debugging-pipe``; the headless shell is the fallback. ``None`` means
the engine tests skip with :data:`SKIP_REASON`.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ENV = "SEVN_CHROME_PATH"
SKIP_REASON = (
    "no Chromium found: set SEVN_CHROME_PATH or run `pnpm --dir web exec playwright install "
    "chromium`"
)


def _playwright_roots() -> list[Path]:
    override = os.environ.get("PLAYWRIGHT_BROWSERS_PATH")
    roots = [Path(override)] if override and override != "0" else []
    home = Path.home()
    if sys.platform == "darwin":
        roots.append(home / "Library" / "Caches" / "ms-playwright")
    else:
        roots.append(home / ".cache" / "ms-playwright")
    return roots


def _candidates(root: Path) -> list[Path]:
    found: list[Path] = []
    for build in sorted(root.glob("chromium-*"), reverse=True):
        found.extend(
            [
                build
                / "chrome-mac-arm64"
                / "Google Chrome for Testing.app"
                / "Contents"
                / "MacOS"
                / "Google Chrome for Testing",
                build
                / "chrome-mac"
                / "Google Chrome for Testing.app"
                / "Contents"
                / "MacOS"
                / "Google Chrome for Testing",
                build / "chrome-mac" / "Chromium.app" / "Contents" / "MacOS" / "Chromium",
                build / "chrome-linux64" / "chrome",
                build / "chrome-linux" / "chrome",
            ]
        )
    for build in sorted(root.glob("chromium_headless_shell-*"), reverse=True):
        found.extend(
            [
                build / "chrome-mac-arm64" / "chrome-headless-shell",
                build / "chrome-headless-shell-mac-arm64" / "chrome-headless-shell",
                build / "chrome-headless-shell-mac-x64" / "chrome-headless-shell",
                build / "chrome-linux" / "headless_shell",
                build / "chrome-headless-shell-linux64" / "chrome-headless-shell",
            ]
        )
    return found


def find_chromium() -> Path | None:
    """A runnable Chromium binary, or ``None``."""
    configured = os.environ.get(ENV)
    if configured:
        path = Path(configured).expanduser()
        return path if path.is_file() and os.access(path, os.X_OK) else None
    for root in _playwright_roots():
        if not root.is_dir():
            continue
        for path in _candidates(root):
            if path.is_file() and os.access(path, os.X_OK):
                return path
    return None
