"""Routine protocol methods (plan fleet-dashboards, phase 4)."""

from __future__ import annotations

from collections.abc import Awaitable

from sevn.api.errors import raise_protocol
from sevn.config import Settings
from sevn.contracts.methods import (
    RoutineIdParams,
    RoutineRunRecord,
    RoutineRunResult,
    RoutineRunsParams,
    RoutineRunsResult,
    RoutinesCreateParams,
    RoutinesCreateResult,
    RoutinesListParams,
    RoutinesListResult,
    RoutinesUpdateParams,
)
from sevn.domain.errors import DomainError
from sevn.domain.routines import RoutineRecord, RoutineService, routine_event, test_run
from sevn.domain.session import open_session
from sevn.protocol.registry import Ctx, method
from sevn.routines.scheduler import wake
from sevn.routines.service import runs_for_routine
from sevn.routines.webhooks import create_webhook


@method("routines.list", params=RoutinesListParams, result=RoutinesListResult, mutating=False)
async def routines_list(_ctx: Ctx, params: RoutinesListParams) -> RoutinesListResult:
    found = await RoutineService().list(params.bot_id, include_cancelled=params.include_cancelled)
    return RoutinesListResult(routines=found)


def _without_secret(result: dict[str, object]) -> dict[str, object]:
    return {name: value for name, value in result.items() if name != "secret"}


@method(
    "routines.create",
    params=RoutinesCreateParams,
    result=RoutinesCreateResult,
    mutating=True,
    scope="owner",
    stored=_without_secret,
)
async def routines_create(ctx: Ctx, params: RoutinesCreateParams) -> RoutinesCreateResult:
    if params.trigger_kind == "webhook":
        try:
            record, secret = await create_webhook(
                params.bot_id,
                name=params.name,
                text=params.text,
                timezone=params.timezone,
                missed_policy=params.missed_policy,
                continue_agent_id=params.continue_agent_id,
            )
        except DomainError as exc:
            raise_protocol(exc)
        await ctx.hub.emit("routine.updated", record.id, routine_event(record))
        settings = Settings.load()
        route_id = record.route_id
        hook_url = (
            f"http://{settings.http.host}:{settings.http.port}/hooks/{route_id}"
            if route_id
            else None
        )
        hook_public_url = (
            f"{settings.edge.url.rstrip('/')}/v1/hooks/{ctx.hub.identity.host_id}/{route_id}"
            if route_id and settings.edge.url
            else None
        )
        return RoutinesCreateResult(
            **record.model_dump(),
            secret=secret,
            hook_url=hook_url,
            hook_public_url=hook_public_url,
        )
    record = await _changed(
        ctx,
        RoutineService().create(
            params.bot_id,
            name=params.name,
            schedule=params.schedule,
            timezone=params.timezone,
            text=params.text,
            trigger_kind=params.trigger_kind,
            interval_s=params.interval_s,
            once_at=params.once_at,
            missed_policy=params.missed_policy,
            continue_agent_id=params.continue_agent_id,
            silent_allowed=params.silent_allowed,
        ),
    )
    return RoutinesCreateResult(**record.model_dump())


@method(
    "routines.update",
    params=RoutinesUpdateParams,
    result=RoutineRecord,
    mutating=True,
    scope="owner",
)
async def routines_update(ctx: Ctx, params: RoutinesUpdateParams) -> RoutineRecord:
    return await _changed(
        ctx,
        RoutineService().update(
            params.routine_id,
            name=params.name,
            schedule=params.schedule,
            timezone=params.timezone,
            text=params.text,
            trigger_kind=params.trigger_kind,
            interval_s=params.interval_s,
            once_at=params.once_at,
            missed_policy=params.missed_policy,
            continue_agent_id=params.continue_agent_id,
            silent_allowed=params.silent_allowed,
            clear_continue_agent="continue_agent_id" in params.model_fields_set,
        ),
    )


@method(
    "routines.pause", params=RoutineIdParams, result=RoutineRecord, mutating=True, scope="owner"
)
async def routines_pause(ctx: Ctx, params: RoutineIdParams) -> RoutineRecord:
    return await _changed(ctx, RoutineService().pause(params.routine_id))


@method(
    "routines.resume", params=RoutineIdParams, result=RoutineRecord, mutating=True, scope="owner"
)
async def routines_resume(ctx: Ctx, params: RoutineIdParams) -> RoutineRecord:
    return await _changed(ctx, RoutineService().resume(params.routine_id))


@method(
    "routines.cancel", params=RoutineIdParams, result=RoutineRecord, mutating=True, scope="owner"
)
async def routines_cancel(ctx: Ctx, params: RoutineIdParams) -> RoutineRecord:
    return await _changed(ctx, RoutineService().cancel(params.routine_id))


@method(
    "routines.test", params=RoutineIdParams, result=RoutineRunResult, mutating=True, scope="owner"
)
async def routines_test(ctx: Ctx, params: RoutineIdParams) -> RoutineRunResult:
    try:
        job = await test_run(ctx.hub, params.routine_id)
    except DomainError as exc:
        raise_protocol(exc)
    return RoutineRunResult(job_id=job)


@method("routines.runs", params=RoutineRunsParams, result=RoutineRunsResult, mutating=False)
async def routines_runs(_ctx: Ctx, params: RoutineRunsParams) -> RoutineRunsResult:
    async with open_session() as session:
        runs = await runs_for_routine(session, params.routine_id, params.limit)
    return RoutineRunsResult(runs=[RoutineRunRecord.model_validate(run) for run in runs])


async def _changed(ctx: Ctx, work: Awaitable[RoutineRecord]) -> RoutineRecord:
    try:
        record = await work
    except DomainError as exc:
        raise_protocol(exc)
    wake(ctx.hub)
    await ctx.hub.emit("routine.updated", record.id, routine_event(record))
    return record
