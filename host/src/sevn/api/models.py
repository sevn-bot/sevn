"""Model catalog method (D5, D10)."""

from __future__ import annotations

from sevn.contracts.methods import ModelInfo, ModelsListParams, ModelsListResult
from sevn.protocol.registry import Ctx, method
from sevn.runtime.models import list_models
from sevn.runtime.worker import current


@method("models.list", params=ModelsListParams, result=ModelsListResult, mutating=False)
async def models_list(_ctx: Ctx, params: ModelsListParams) -> ModelsListResult:
    found = await list_models()
    models = [ModelInfo(id=item.id, provider=item.provider, name=item.name) for item in found]
    worker = current()
    if params.include_cli and worker is not None:
        models.extend(
            ModelInfo(id=identifier, provider=provider, name=name)
            for identifier, provider, name in await worker.cli_models()
        )
    return ModelsListResult(models=models)
