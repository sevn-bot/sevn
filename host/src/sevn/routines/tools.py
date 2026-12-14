"""Bot-scoped routine tools."""

from __future__ import annotations

from sevn.domain.routines import RoutineService, routine_event, test_run
from sevn.routines.scheduler import wake
from sevn.tools.registry import TurnDeps, register_toolset
from sevn.tools.routine import routine_toolset


def _management_tools(deps: TurnDeps) -> dict[str, object]:
    from sevn.runtime.worker import current

    service = RoutineService()

    async def list_routines() -> list[dict[str, object]]:
        """List the bot's active and paused routines."""
        return [row.model_dump(mode="json") for row in await service.list(deps.bot_id)]

    async def owned(routine_id: str) -> bool:
        return any(row.id == routine_id for row in await service.list(deps.bot_id))

    async def create_routine(
        name: str,
        instruction: str,
        schedule: str,
        timezone: str = "UTC",
    ) -> dict[str, object]:
        """Schedule a cron expression or preset for this bot."""
        record = await service.create(
            deps.bot_id, name=name, text=instruction, schedule=schedule, timezone=timezone
        )
        worker = current()
        if worker is not None:
            wake(worker.hub)
            await worker.hub.emit("routine.updated", record.id, routine_event(record))
        return record.model_dump(mode="json")

    async def update_routine(
        routine_id: str,
        instruction: str | None = None,
        schedule: str | None = None,
        timezone: str | None = None,
        name: str | None = None,
    ) -> dict[str, object]:
        """Edit one of this bot's routines."""
        if not await owned(routine_id):
            return {"error": "routine not found"}
        record = await service.update(
            routine_id,
            text=instruction,
            schedule=schedule,
            timezone=timezone,
            name=name,
        )
        worker = current()
        if worker is not None:
            wake(worker.hub)
            await worker.hub.emit("routine.updated", record.id, routine_event(record))
        return record.model_dump(mode="json")

    async def delete_routine(routine_id: str) -> dict[str, object]:
        """Cancel one of this bot's routines and preserve its run history."""
        if not await owned(routine_id):
            return {"error": "routine not found"}
        record = await service.cancel(routine_id)
        worker = current()
        if worker is not None:
            wake(worker.hub)
            await worker.hub.emit("routine.updated", record.id, routine_event(record))
        return record.model_dump(mode="json")

    async def run_routine(routine_id: str) -> dict[str, object]:
        """Run one of this bot's routines now."""
        if not await owned(routine_id):
            return {"error": "routine not found"}
        worker = current()
        if worker is None:
            return {"error": "worker unavailable"}
        return {"job_id": await test_run(worker.hub, routine_id)}

    return {
        "routine.list": list_routines,
        "routine.create": create_routine,
        "routine.update": update_routine,
        "routine.delete": delete_routine,
        "routine.test": run_routine,
        **(routine_toolset(deps) if deps.routine_silence else {}),
    }


register_toolset(
    "routines",
    _management_tools,
    {"routine.no_update", "routine.silent"},
    deferred={"routine.list", "routine.create", "routine.update", "routine.delete", "routine.test"},
)
