"""Protocol core: sessions, dispatch, and the event hub (spec §3.0.2)."""

from sevn.contracts.events import AGUI_CAP

PROTOCOL_VERSION = 1
HOST_CAPS: tuple[str, ...] = (AGUI_CAP,)
