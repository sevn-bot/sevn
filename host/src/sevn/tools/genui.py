"""Expose the same validated surface tool through all runtime toolsets."""

from sevn.contracts.errors import JsonObject
from sevn.genui.errors import SurfaceError
from sevn.genui.surfaces import render_surface
from sevn.tools.registry import TurnDeps, register_toolset


def genui_toolset(deps: TurnDeps) -> dict[str, object]:
    async def render_ui(surface_id: str, messages: list[JsonObject]) -> JsonObject:
        """Show or update a surface using A2UI v0.9 messages and the sevn catalog."""
        from sevn.runtime.worker import current

        worker = current()
        try:
            result = await render_surface(
                surface_id=surface_id,
                agent_id=deps.agent_id,
                turn_id=deps.turn_id,
                messages=messages,
                hub=worker.hub if worker is not None else None,
            )
        except SurfaceError as exc:
            return {"error": exc.code, "message": exc.message}
        return {"surface_id": result.surface_id, "version": result.version}

    return {"render_ui": render_ui}


register_toolset("genui", genui_toolset, {"render_ui"})
