"""Tools expose secret handles and metadata, never stored values."""

from pydantic import ValidationError

from sevn.contracts.errors import JsonObject, ProtocolError
from sevn.genui.errors import SurfaceError
from sevn.secrets.refs import SecretKind, SecretScope, metadata
from sevn.secrets.requests import SecretPrompt, request_secret
from sevn.tools.registry import TurnDeps, register_toolset


def secret_toolset(deps: TurnDeps) -> dict[str, object]:
    async def request(
        name: str,
        label: str,
        help: str | None = None,
        help_url: str | None = None,
        kind: SecretKind = "api_key",
        scope: SecretScope = "host",
    ) -> JsonObject:
        """Ask the user to enter a secret in a host-managed form. Returns only a handle."""
        from sevn.runtime.worker import current

        try:
            prompt = SecretPrompt(
                name=name, label=label, help=help, help_url=help_url, kind=kind, scope=scope
            )
            worker = current()
            return await request_secret(
                prompt,
                bot_id=deps.bot_id,
                agent_id=deps.agent_id,
                turn_id=deps.turn_id,
                hub=worker.hub if worker is not None else None,
            )
        except ValidationError:
            return {"error": "invalid_params", "message": "invalid secret request"}
        except (ProtocolError, SurfaceError) as exc:
            return {"error": exc.code, "message": exc.message}

    async def list_secrets() -> list[dict[str, str]]:
        """List usable secret names and scope."""
        return [
            {"name": item.name, "scope": item.scope, "kind": item.kind}
            for item in await metadata()
            if item.scope == "host" or item.owner_id in {deps.bot_id, deps.agent_id}
        ]

    return {"secret.request": request, "secret.list": list_secrets}


register_toolset("secrets", secret_toolset, {"secret.request"}, deferred={"secret.list"})
