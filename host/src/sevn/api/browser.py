"""Owner-only methods for a bot's live browser view and assists (plan 0060 D5, D6).

``browser.view.open`` starts a CDP screencast of the bot's active tab on the
caller's binary stream channel; ``browser.view.close`` stops it. ``browser.input``
drives the page, and only while the bot has a pending assist. ``browser.assist.done``
ends an assist, which wakes the waiting ``browser.assist`` tool.
"""

from __future__ import annotations

import contextlib
from dataclasses import dataclass

from sevn.browser.assist import dispatch_input, finish_assist, is_interactive, pending_assists
from sevn.browser.cdp import CDPError
from sevn.browser.errors import BrowserError
from sevn.browser.screencast import Screencast
from sevn.browser.tools import require_browser_enabled, view_session
from sevn.contracts.errors import ProtocolError
from sevn.contracts.methods import (
    BrowserAssist,
    BrowserAssistDoneParams,
    BrowserAssistDoneResult,
    BrowserInputParams,
    BrowserInputResult,
    BrowserViewCloseParams,
    BrowserViewCloseResult,
    BrowserViewOpenParams,
    BrowserViewOpenResult,
)
from sevn.domain.ids import new_id
from sevn.domain.session import open_session
from sevn.protocol.registry import Ctx, method
from sevn.protocol.session import Session
from sevn.store.models import Bot


@dataclass(slots=True)
class _View:
    owner: Session
    cast: Screencast


# Open views by id, tied to the owning session and stopped when it closes.
_views: dict[str, _View] = {}
_hooked_owners: set[int] = set()


def _protocol(exc: BrowserError) -> ProtocolError:
    match exc.code:
        case "not_found":
            return ProtocolError("not_found", exc.message)
        case "not_interactive":
            return ProtocolError("not_interactive", exc.message)
        case "invalid_params" | "stale_ref":
            return ProtocolError("invalid_params", exc.message)
        case "disabled":
            return ProtocolError("forbidden", exc.message)
        case _:
            return ProtocolError("internal", exc.message)


async def _known_bot(bot_id: str) -> None:
    async with open_session() as session:
        if await session.get(Bot, bot_id) is None:
            raise ProtocolError("not_found", "bot not found")


def _assist(bot_id: str) -> BrowserAssist | None:
    waiting = pending_assists(bot_id)
    if not waiting:
        return None
    return BrowserAssist(assist_id=waiting[0].assist_id, reason=waiting[0].reason)


async def _stop(view_id: str) -> bool:
    view = _views.pop(view_id, None)
    if view is None:
        return False
    await view.cast.stop()
    return True


async def _close_owner(owner: int) -> None:
    _hooked_owners.discard(owner)
    for view_id in [vid for vid, view in _views.items() if id(view.owner) == owner]:
        await _stop(view_id)


def _hook_owner(session: Session) -> None:
    owner = id(session)
    if owner in _hooked_owners:
        return
    _hooked_owners.add(owner)
    session.on_close(lambda owner=owner: _close_owner(owner))


@method(
    "browser.view.open",
    params=BrowserViewOpenParams,
    result=BrowserViewOpenResult,
    mutating=False,
    scope="owner",
)
async def browser_view_open(ctx: Ctx, params: BrowserViewOpenParams) -> BrowserViewOpenResult:
    if not isinstance(ctx, Session) or not ctx.supports_streams:
        raise ProtocolError("invalid_params", "this connection cannot carry the browser view")
    await _known_bot(params.bot_id)
    _hook_owner(ctx)
    # One view per bot per connection: a reopen replaces the old one. A view whose
    # owner session has closed is stale and must not keep casting into a new viewer.
    for view_id, view in list(_views.items()):
        if view.cast.bot_id == params.bot_id and (view.owner is ctx or view.owner.closed):
            await _stop(view_id)
    try:
        page = await view_session(params.bot_id)
    except BrowserError as exc:
        raise _protocol(exc) from None
    if page is None:
        return BrowserViewOpenResult(view_id=None, assist=_assist(params.bot_id))
    if ctx.closed:
        raise ProtocolError("not_found", "the connection closed")
    view_id = new_id("view_")

    def ended() -> None:
        _views.pop(view_id, None)

    cast = Screencast(
        page, ctx.send_stream_frame, bot_id=params.bot_id, view_id=view_id, on_end=ended
    )
    _views[view_id] = _View(owner=ctx, cast=cast)
    try:
        await cast.start()
    except (CDPError, RuntimeError, ConnectionError, TimeoutError):
        with contextlib.suppress(CDPError, RuntimeError, ConnectionError, TimeoutError):
            await _stop(view_id)
        raise ProtocolError("not_found", "the bot's browser is not responding") from None
    if ctx.closed:
        await _stop(view_id)
        raise ProtocolError("not_found", "the connection closed")
    return BrowserViewOpenResult(view_id=view_id, assist=_assist(params.bot_id))


@method(
    "browser.view.close",
    params=BrowserViewCloseParams,
    result=BrowserViewCloseResult,
    mutating=False,
    scope="owner",
)
async def browser_view_close(ctx: Ctx, params: BrowserViewCloseParams) -> BrowserViewCloseResult:
    view = _views.get(params.view_id)
    if view is None:
        return BrowserViewCloseResult(closed=False)
    if not (isinstance(ctx, Session) and view.owner is ctx) and not view.owner.closed:
        return BrowserViewCloseResult(closed=False)
    return BrowserViewCloseResult(closed=await _stop(params.view_id))


@method(
    "browser.input",
    params=BrowserInputParams,
    result=BrowserInputResult,
    mutating=False,
    scope="owner",
)
async def browser_input(ctx: Ctx, params: BrowserInputParams) -> BrowserInputResult:
    if not is_interactive(params.bot_id):
        raise ProtocolError(
            "not_interactive", "the bot's browser takes input only while it asks for assist"
        )
    try:
        await require_browser_enabled(params.bot_id)
        # Input belongs to the page this session is watching, not whatever tab the
        # bot has made active since the view opened.
        session = None
        if isinstance(ctx, Session):
            for view in _views.values():
                if view.owner is ctx and view.cast.bot_id == params.bot_id:
                    session = view.cast.session
                    break
        if session is None:
            session = await view_session(params.bot_id)
        if session is None:
            raise BrowserError("not_found", "the bot's browser is not running")
        await dispatch_input(session, params.model_dump(exclude_none=True, exclude={"bot_id"}))
    except BrowserError as exc:
        raise _protocol(exc) from None
    except (CDPError, RuntimeError, ConnectionError, TimeoutError):
        raise ProtocolError("not_found", "the bot's browser is not responding") from None
    return BrowserInputResult(ok=True)


@method(
    "browser.assist.done",
    params=BrowserAssistDoneParams,
    result=BrowserAssistDoneResult,
    mutating=True,
    scope="owner",
)
async def browser_assist_done(
    _ctx: Ctx, params: BrowserAssistDoneParams
) -> BrowserAssistDoneResult:
    try:
        finish_assist(params.assist_id)
    except BrowserError as exc:
        raise _protocol(exc) from None
    return BrowserAssistDoneResult(done=True)


__all__ = ["browser_assist_done", "browser_input", "browser_view_close", "browser_view_open"]
