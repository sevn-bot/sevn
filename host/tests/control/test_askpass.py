"""The approval channel for a privileged host operation remains private and single use."""

import asyncio
import stat

import pytest
from support.canary import canary
from support.chat import arm_home

pytestmark = pytest.mark.xfail(reason="green after W4", strict=False)


async def test_askpass_socket_single_use_0600(tmp_path, monkeypatch):
    from sevn.control.askpass import password_socket

    arm_home(monkeypatch, tmp_path)
    with canary() as capture:

        async def answer():
            return capture.value

        async with password_socket(tmp_path / "run", answer) as path:
            assert stat.S_IMODE(path.stat().st_mode) == 0o600
            reader, writer = await asyncio.open_unix_connection(str(path))
            assert (
                await asyncio.wait_for(reader.readline(), timeout=3)
            ).decode().strip() == capture.value
            writer.close()
            await writer.wait_closed()
            try:
                duplicate_reader, duplicate = await asyncio.open_unix_connection(str(path))
            except OSError:
                pass
            else:
                assert not await asyncio.wait_for(duplicate_reader.read(), timeout=3)
                duplicate.close()
                await duplicate.wait_closed()
        assert not path.exists()
        capture.assert_absent(capture.value)
