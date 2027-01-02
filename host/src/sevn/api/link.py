"""Local WebRTC signalling methods on the authenticated WS session (plan 0065 D4)."""

from __future__ import annotations

from typing import cast

from sevn.contracts.errors import ProtocolError
from sevn.contracts.methods import (
    LinkCandidateParams,
    LinkCloseParams,
    LinkOfferParams,
    LinkOfferResult,
    LinkOkResult,
)
from sevn.protocol.registry import Ctx, method
from sevn.protocol.session import Session
from sevn.transports import link as link_transport


def _supervisor():
    supervisor = link_transport.active()
    if supervisor is None or not supervisor.enabled:
        raise ProtocolError("link_unavailable", "sevn-link is not running")
    return supervisor


def _session(ctx: Ctx) -> Session:
    if not isinstance(ctx, Session):
        raise ProtocolError("link_unavailable", "link signalling requires a session")
    return ctx


@method("link.offer", params=LinkOfferParams, result=LinkOfferResult, mutating=False, scope="owner")
async def link_offer(ctx: Ctx, params: LinkOfferParams) -> LinkOfferResult:
    supervisor = _supervisor()
    session = _session(ctx)
    try:
        answer = await supervisor.offer(session, params.sdp)
    except link_transport.LinkUnavailable as exc:
        raise ProtocolError("link_unavailable", str(exc)) from exc
    except link_transport.LinkSignallingError as exc:
        raise ProtocolError("link_unavailable", str(exc)) from exc
    candidates = answer.get("candidates", [])
    if not isinstance(candidates, list):
        candidates = []
    return LinkOfferResult(
        answer_sdp=str(answer.get("answer_sdp", "")),
        candidates=[str(item) for item in cast("list[object]", candidates)],
    )


@method(
    "link.candidate",
    params=LinkCandidateParams,
    result=LinkOkResult,
    mutating=False,
    scope="owner",
)
async def link_candidate(ctx: Ctx, params: LinkCandidateParams) -> LinkOkResult:
    supervisor = _supervisor()
    session = _session(ctx)
    try:
        await supervisor.candidate(
            session,
            params.candidate,
            sdp_mid=params.sdp_mid,
            sdp_mline_index=params.sdp_mline_index,
        )
    except link_transport.LinkSignallingError as exc:
        raise ProtocolError("invalid_params", str(exc)) from exc
    except link_transport.LinkUnavailable as exc:
        raise ProtocolError("link_unavailable", str(exc)) from exc
    return LinkOkResult(ok=True)


@method("link.close", params=LinkCloseParams, result=LinkOkResult, mutating=False, scope="owner")
async def link_close(ctx: Ctx, params: LinkCloseParams) -> LinkOkResult:
    _ = params
    supervisor = link_transport.active()
    session = _session(ctx)
    if supervisor is not None:
        try:
            await supervisor.close_session(session)
        except link_transport.LinkUnavailable as exc:
            raise ProtocolError("link_unavailable", str(exc)) from exc
    return LinkOkResult(ok=True)
