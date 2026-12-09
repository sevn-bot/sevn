"""Owner controls for the installed skills library."""

from sevn.api.errors import raise_protocol
from sevn.contracts.methods import (
    SkillsEnableParams,
    SkillsListParams,
    SkillsListResult,
    SkillsResult,
    SkillSummary,
)
from sevn.domain.errors import DomainError
from sevn.protocol.registry import Ctx, method
from sevn.skills.library import SkillLibrary
from sevn.skills.tools import list_bot_skills


@method(
    "skills.list", params=SkillsListParams, result=SkillsListResult, mutating=False, scope="owner"
)
async def skills_list(_ctx: Ctx, params: SkillsListParams) -> SkillsListResult:
    try:
        entries = await list_bot_skills(params.bot_id)
    except DomainError as exc:
        raise_protocol(exc)
    return SkillsListResult(skills=[SkillSummary.model_validate(entry) for entry in entries])


@method(
    "skills.enable", params=SkillsEnableParams, result=SkillsResult, mutating=True, scope="owner"
)
async def skills_enable(_ctx: Ctx, params: SkillsEnableParams) -> SkillsResult:
    try:
        await SkillLibrary().enable(params.bot_id, params.name, params.on)
    except DomainError as exc:
        raise_protocol(exc)
    return SkillsResult(ok=True)
