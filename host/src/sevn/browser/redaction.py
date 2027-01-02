"""Scrub browser profile and credential-store paths from tool output and logs.

A bot's Chrome profile holds its cookies and saved logins. Its path, and the
``Cookies`` / ``Login Data`` / ``Web Data`` stores inside it, never reach a model.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Final

from sevn.browser.cdp.protocol import CDPMessage, as_object

REDACTED: Final[str] = "<redacted-browser-path>"
_PATH_CHAR: Final[str] = r"[^\s\"']"
# Matches start only where a path token starts, so a long token costs one linear scan.
_PATH_START: Final[str] = r"(?<![^\s\"'])"
_USER_DATA_DIR = re.compile(rf"(--user-data-dir=)({_PATH_CHAR}+)")
# $SEVN_HOME/browser/<bot_id>/… (this host's per-bot profiles).
_BOT_PROFILE = re.compile(
    rf"{_PATH_START}{_PATH_CHAR}*[/\\]browser[/\\]bot_[A-Za-z0-9_-]+(?:[/\\]{_PATH_CHAR}*)?"
)
_CREDENTIAL_FILE = re.compile(
    rf"{_PATH_START}{_PATH_CHAR}*[/\\]Default[/\\](?:Cookies|Login Data|Web Data){_PATH_CHAR}*",
    re.IGNORECASE,
)


def redact_browser_credential_paths(text: str) -> str:
    """Replace profile directories and credential-store paths in ``text``."""
    if not text:
        return text
    out = _USER_DATA_DIR.sub(rf"\g<1>{REDACTED}", text)
    out = _BOT_PROFILE.sub(REDACTED, out)
    return _CREDENTIAL_FILE.sub(REDACTED, out)


def redact_browser_tool_payload(
    envelope: str | CDPMessage, *, profile_dir: Path | None = None
) -> CDPMessage:
    """A tool result with ``profile_dir`` and credential paths scrubbed from every value."""
    data: object = json.loads(envelope) if isinstance(envelope, str) else envelope
    blob = json.dumps(data)
    if profile_dir is not None:
        # Longest first, so the profile prefix does not split a longer match.
        for path in (profile_dir / "Default", profile_dir):
            for form in (str(path), json.dumps(str(path))[1:-1]):
                blob = blob.replace(form, REDACTED)
    parsed: object = json.loads(redact_browser_credential_paths(blob))
    found = as_object(parsed)
    return found if found or parsed == {} else {"value": parsed}


__all__ = ["REDACTED", "redact_browser_credential_paths", "redact_browser_tool_payload"]
