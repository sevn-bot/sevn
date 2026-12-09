"""Host profile checks for native runtimes outside the managed shell."""

import asyncio

from sevn.control import profile
from sevn.runtime.errors import TurnError


async def restricted_host() -> bool:
    return (await asyncio.to_thread(profile.effective)).profile.level == "restricted"


async def require_native_access(runtime: str) -> None:
    if await restricted_host():
        raise TurnError(f"{runtime} is unavailable under the restricted host profile")
