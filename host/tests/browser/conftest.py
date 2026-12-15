"""Fixtures for the browser RED suite (plan 0060 W1).

Product imports stay inside fixtures and tests, so collection succeeds before
``sevn.browser`` exists. Engine tests run headless Chromium against the local
pages in ``host/tests/fixtures/pages`` served on 127.0.0.1; they skip, with a
reason, when no Chromium is installed.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import pytest
from fakes.fake_cdp import FakeCDPServer
from support.browser import PAGES
from support.chromium import SKIP_REASON, find_chromium
from support.fileserver import FileServer, serve_files


@pytest.fixture
def chromium() -> Path:
    """A Chromium binary, or skip the test with a clear reason."""
    found = find_chromium()
    if found is None:
        pytest.skip(SKIP_REASON)
    return found


@pytest.fixture
def pages() -> Iterator[FileServer]:
    """The fixture pages on a loopback HTTP server. ``slow-asset.png`` answers after 1 s."""
    with serve_files(PAGES) as server:
        server.slow["/slow-asset.png"] = 1.0
        yield server


@pytest.fixture
async def fake_cdp() -> AsyncIterator[FakeCDPServer]:
    server = FakeCDPServer()
    await server.start()
    try:
        yield server
    finally:
        await server.stop()


@pytest.fixture
async def close_browsers() -> AsyncIterator[None]:
    """Close every bot browser the test launched, even when it fails."""
    yield
    try:
        from sevn.browser.lifecycle import close_all
    except ImportError:
        return
    await close_all()
