"""Owner-session endpoints for secret submissions and metadata."""

from sevn.contracts.errors import ProtocolError
from sevn.contracts.methods import (
    SecretNameParams,
    SecretRemoveResult,
    SecretsListParams,
    SecretsListResult,
    SecretSubmitParams,
)
from sevn.protocol.registry import Ctx, method
from sevn.secrets.refs import metadata
from sevn.secrets.requests import Receipt, begin_rotation, remove_secret, submit_secret


@method(
    "secret.submit",
    params=SecretSubmitParams,
    result=Receipt,
    mutating=True,
    scope="owner",
    sensitive=True,
)
async def secret_submit(ctx: Ctx, params: SecretSubmitParams) -> Receipt:
    if not params.op_id:
        raise ProtocolError("op_id_required", "op_id required")
    return await submit_secret(
        ctx.hub,
        requester=ctx.device_id or "host",
        request_id=params.request_id,
        value=params.value.get_secret_value(),
        op_id=params.op_id,
    )


@method(
    "secrets.list",
    params=SecretsListParams,
    result=SecretsListResult,
    mutating=False,
    scope="owner",
)
async def secrets_list(_ctx: Ctx, _params: SecretsListParams) -> SecretsListResult:
    return SecretsListResult(secrets=await metadata())


@method("secrets.rotate", params=SecretNameParams, result=Receipt, mutating=True, scope="owner")
async def secrets_rotate(_ctx: Ctx, params: SecretNameParams) -> Receipt:
    return await begin_rotation(params.name, scope=params.scope, owner_id=params.owner_id)


@method(
    "secrets.remove",
    params=SecretNameParams,
    result=SecretRemoveResult,
    mutating=True,
    scope="owner",
)
async def secrets_remove(_ctx: Ctx, params: SecretNameParams) -> SecretRemoveResult:
    await remove_secret(params.name, scope=params.scope, owner_id=params.owner_id)
    return SecretRemoveResult(name=params.name)
