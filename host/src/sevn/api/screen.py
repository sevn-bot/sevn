"""Owner-only screen viewing, control, snapshot and Stop bot methods (plan 0075 D1)."""

from __future__ import annotations

from sevn.api.errors import raise_protocol
from sevn.computer import screen as screen_service
from sevn.computer.errors import ComputerError
from sevn.contracts.errors import ProtocolError
from sevn.contracts.methods import (
    ScreenCloseParams,
    ScreenCloseResult,
    ScreenControlParams,
    ScreenControlResult,
    ScreenInputParams,
    ScreenInputResult,
    ScreenOpenParams,
    ScreenOpenResult,
    ScreenSignal,
    ScreenSnapshotParams,
    ScreenSnapshotResult,
    ScreenSourceInfo,
    ScreenSourcesParams,
    ScreenSourcesResult,
    ScreenStopBotParams,
    ScreenStopBotResult,
)
from sevn.domain.errors import DomainError
from sevn.protocol.registry import Ctx, method


def _server_error(exc: ComputerError) -> ProtocolError:
    return ProtocolError(screen_service.error_code(exc.code), exc.message)


def _require_owner(ctx: Ctx) -> None:
    """Screen access is owner-only even though member currently maps to owner elsewhere."""
    if ctx.scope != "owner":
        raise ProtocolError("forbidden", "screen access requires the owner scope")


@method(
    "screen.sources",
    params=ScreenSourcesParams,
    result=ScreenSourcesResult,
    mutating=False,
    scope="owner",
)
async def screen_sources(ctx: Ctx, params: ScreenSourcesParams) -> ScreenSourcesResult:
    _require_owner(ctx)
    try:
        found = await screen_service.sources(params.bot_id)
    except DomainError as exc:
        raise_protocol(exc)
    return ScreenSourcesResult(
        sources=[
            ScreenSourceInfo(
                source=item.source,
                available=item.available,
                status=item.status,
                control=item.control,
                reason=item.reason,
            )
            for item in found
        ]
    )


@method(
    "screen.open",
    params=ScreenOpenParams,
    result=ScreenOpenResult,
    mutating=False,
    scope="owner",
)
async def screen_open(ctx: Ctx, params: ScreenOpenParams) -> ScreenOpenResult:
    try:
        session_id, signal = await screen_service.open_screen(
            ctx,
            bot_id=params.bot_id,
            source=params.source,
            mode=params.mode,
        )
    except DomainError as exc:
        raise_protocol(exc)
    except ProtocolError:
        raise
    except ComputerError as exc:
        raise _server_error(exc) from None
    return ScreenOpenResult(
        session_id=session_id,
        signal=ScreenSignal.model_validate(signal),
    )


@method(
    "screen.control",
    params=ScreenControlParams,
    result=ScreenControlResult,
    mutating=False,
    scope="owner",
)
async def screen_control(ctx: Ctx, params: ScreenControlParams) -> ScreenControlResult:
    control, paused = await screen_service.control_session(
        ctx, session_id=params.session_id, on=params.on
    )
    return ScreenControlResult(ok=True, control=control, paused=paused)


@method(
    "screen.close",
    params=ScreenCloseParams,
    result=ScreenCloseResult,
    mutating=False,
    scope="owner",
)
async def screen_close(ctx: Ctx, params: ScreenCloseParams) -> ScreenCloseResult:
    closed = await screen_service.close_session(ctx, session_id=params.session_id)
    return ScreenCloseResult(closed=closed)


@method(
    "screen.snapshot",
    params=ScreenSnapshotParams,
    result=ScreenSnapshotResult,
    mutating=False,
    scope="owner",
)
async def screen_snapshot(ctx: Ctx, params: ScreenSnapshotParams) -> ScreenSnapshotResult:
    _require_owner(ctx)
    try:
        frame = await screen_service.snapshot(params.bot_id, params.source)
    except DomainError as exc:
        raise_protocol(exc)
    except ProtocolError:
        raise
    return ScreenSnapshotResult.model_validate(frame)


@method(
    "screen.input",
    params=ScreenInputParams,
    result=ScreenInputResult,
    mutating=False,
    scope="owner",
)
async def screen_input(ctx: Ctx, params: ScreenInputParams) -> ScreenInputResult:
    ok = await screen_service.send_input(ctx, session_id=params.session_id, event=params.event)
    return ScreenInputResult(ok=ok)


@method(
    "screen.stop_bot",
    params=ScreenStopBotParams,
    result=ScreenStopBotResult,
    mutating=False,
    scope="owner",
)
async def screen_stop_bot(ctx: Ctx, params: ScreenStopBotParams) -> ScreenStopBotResult:
    try:
        result = await screen_service.stop_bot(
            ctx, bot_id=params.bot_id, session_id=params.session_id
        )
    except DomainError as exc:
        raise_protocol(exc)
    return ScreenStopBotResult.model_validate(result)


__all__ = [
    "screen_close",
    "screen_control",
    "screen_input",
    "screen_open",
    "screen_snapshot",
    "screen_sources",
    "screen_stop_bot",
]
