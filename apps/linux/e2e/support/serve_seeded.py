"""`sevn serve` for the Linux app smoke test, with an approval it can seed on request.

A host relays `pending.created` to its devices only from its own process, so the web e2e seed
(`web/e2e/support/seed_bot_review.py`) must run inside it. When the test creates
`<SEVN_HOME>/run/seed-approval`, the seed runs on the host's loop.

Usage: ``python apps/linux/e2e/support/serve_seeded.py serve --home <home> ...``
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import runpy
from collections.abc import AsyncGenerator
from pathlib import Path

import sevn.cli
from fastapi import FastAPI
from sevn.config import Settings
from sevn.http import create_app

SEED = Path(__file__).parents[4] / "web/e2e/support/seed_bot_review.py"


async def _seed_on_request(home: Path) -> None:
    flag = home / "run" / "seed-approval"
    # The e2e driver creates this file from another process; there is no event to await.
    while not flag.exists():  # noqa: ASYNC110 - polling an external test flag
        await asyncio.sleep(0.2)
    await runpy.run_path(str(SEED))["seed"](str(home))


def create_seeded_app(settings: Settings) -> FastAPI:
    """The product app, plus one task that waits for the seed request while it runs."""
    app = create_app(settings)
    if not isinstance(app, FastAPI):
        raise TypeError("sevn.http.create_app no longer returns the FastAPI app")
    serve = app.router.lifespan_context

    @contextlib.asynccontextmanager
    async def lifespan(scope_app: FastAPI) -> AsyncGenerator[None]:
        async with serve(scope_app):
            seeding = asyncio.create_task(_seed_on_request(Path(os.environ["SEVN_HOME"])))
            try:
                yield
            finally:
                seeding.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await seeding

    app.router.lifespan_context = lifespan
    return app


if __name__ == "__main__":
    sevn.cli.create_app = create_seeded_app
    sevn.cli.app()
