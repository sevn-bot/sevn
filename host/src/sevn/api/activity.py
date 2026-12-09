"""History behind the app shell's Actions tab."""

from sevn.contracts.panel import HistoryParams, HistoryResult
from sevn.protocol.registry import Ctx, method
from sevn.runtime.activity import history


@method("history.read", params=HistoryParams, result=HistoryResult, mutating=False)
async def read_history(_ctx: Ctx, params: HistoryParams) -> HistoryResult:
    return await history(params)
