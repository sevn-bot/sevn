"""Translate the replayable sevn event stream for AG-UI sessions."""

from __future__ import annotations

from sevn.contracts.events import AGUI_ONLY_TICKS
from sevn.contracts.frames import Evt, Tick, dump, parse

_DIALECT = {
    "turn.started": "RUN_STARTED",
    "turn.finished": "RUN_FINISHED",
    "turn.delta": "TEXT_MESSAGE_CONTENT",
}
_CUSTOM_PREFIXES = ("turn.", "job.", "route.", "pending.", "secret.")


def event_for_session(frame: str, *, agui: bool) -> str | None:
    if not frame.endswith((',"t":"evt"}', ',"t":"tick"}')):
        return frame
    if not agui and frame.endswith(',"t":"evt"}'):
        return frame
    parsed = parse(frame)
    if not isinstance(parsed, (Evt, Tick)):
        return frame
    if not agui:
        return None if parsed.k in AGUI_ONLY_TICKS else frame
    if parsed.k in _DIALECT:
        parsed.k = _DIALECT[parsed.k]
        if parsed.k == "TEXT_MESSAGE_CONTENT":
            parsed.d["messageId"] = parsed.d.get("turn_id")
            parsed.d["delta"] = parsed.d.get("text")
        else:
            parsed.d["runId"] = parsed.d.get("turn_id")
        return dump(parsed)
    if parsed.k == "ui.surface":
        parsed.k = "STATE_SNAPSHOT" if parsed.d.get("version") == 1 else "STATE_DELTA"
        return dump(parsed)
    if parsed.k.startswith(_CUSTOM_PREFIXES):
        parsed.d = {"name": parsed.k, "value": parsed.d}
        parsed.k = "CUSTOM"
        return dump(parsed)
    return frame
