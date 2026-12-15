"""The ``browser_profiles`` record of each bot's dedicated Chrome profile (plan 0060 D2).

The profile directory itself (cookies, logins) lives at ``$SEVN_HOME/browser/<bot_id>/``;
the row says it exists and when the bot last used it. Deleting the bot drops the row.
"""

from __future__ import annotations

from pathlib import Path

from sevn.domain.session import open_session
from sevn.store.db import utcnow
from sevn.store.models import BrowserProfile


async def record_profile(bot_id: str, profile: Path) -> None:
    """Insert or touch the bot's profile row."""
    now = utcnow()
    async with open_session() as session:
        row = await session.get(BrowserProfile, bot_id)
        if row is None:
            session.add(
                BrowserProfile(bot_id=bot_id, path=str(profile), created_at=now, last_used_at=now)
            )
        else:
            row.path = str(profile)
            row.last_used_at = now
        await session.commit()


__all__ = ["record_profile"]
