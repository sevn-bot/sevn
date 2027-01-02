"""The right-hand Files panel goes through scoped, bounded protocol reads."""

import asyncio
from contextlib import suppress
from pathlib import Path

import pytest
from support.chat import connected, error_body, load_modules, mint_id, ok, request


async def test_files_list_read_and_size_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    load_modules("sevn.http")

    async with connected(tmp_path, monkeypatch) as (_, client):
        created, _ = await request(
            client, "bots.create", {"name": "Files", "op_id": mint_id("op_")}
        )
        bot = ok(created)
        workspace = Path(str(bot["workspace_path"]))
        (workspace / "note.md").write_text("a note", encoding="utf-8")
        (workspace / "large.txt").write_bytes(b"x" * (1024 * 1024 + 1))
        listing, _ = await request(client, "files.list", {"bot_id": bot["id"], "path": ""})
        assert "note.md" in [entry["name"] for entry in ok(listing)["entries"]]
        preview, _ = await request(client, "files.read", {"bot_id": bot["id"], "path": "note.md"})
        assert ok(preview)["text"] == "a note"
        oversized, _ = await request(
            client, "files.read", {"bot_id": bot["id"], "path": "large.txt"}
        )
        assert error_body(oversized)["code"] == "file_too_large"


@pytest.mark.parametrize(
    "relative", ["../private", "/outside-fixture/note", "outside", ".git/config"]
)
async def test_files_refuses_workspace_escapes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, relative: str
) -> None:
    load_modules("sevn.http")

    async with connected(tmp_path, monkeypatch) as (_, client):
        created, _ = await request(
            client, "bots.create", {"name": "My files", "op_id": mint_id("op_")}
        )
        bot = ok(created)
        workspace = Path(str(bot["workspace_path"]))
        private = workspace.parent / "private"
        private.write_text("outside workspace", encoding="utf-8")
        (workspace / "outside").symlink_to(private)
        frame, _ = await request(client, "files.read", {"bot_id": bot["id"], "path": relative})
        body = error_body(frame)
        assert body["code"] == "path_outside_workspace"
        assert body["message"]


async def test_files_preview_redacts_registered_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from support.canary import canary

    load_modules("sevn.http")

    async with connected(tmp_path, monkeypatch) as (_, client):
        created, _ = await request(
            client, "bots.create", {"name": "Files", "op_id": mint_id("op_")}
        )
        bot = ok(created)
        with canary() as probe:
            (Path(str(bot["workspace_path"])) / "trace.txt").write_text(
                "value=" + probe.value, encoding="utf-8"
            )
            preview, _ = await request(
                client, "files.read", {"bot_id": bot["id"], "path": "trace.txt"}
            )
            text = str(ok(preview)["text"])
            assert text.startswith("value=") and probe.value not in text
            probe.assert_absent(probe.value)


async def test_files_hides_private_names_regardless_of_case(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    load_modules("sevn.http")

    async with connected(tmp_path, monkeypatch) as (_, client):
        created, _ = await request(
            client, "bots.create", {"name": "Files", "op_id": mint_id("op_")}
        )
        bot = ok(created)
        workspace = Path(str(bot["workspace_path"]))
        private = workspace / ".SeVn"
        private.mkdir(exist_ok=True)
        (private / "note.md").write_text("private fixture", encoding="utf-8")
        for name in (".EnV", ".ENV.LoCaL"):
            (workspace / name).write_text("private fixture", encoding="utf-8")
        (workspace / "Visible.md").write_text("visible fixture", encoding="utf-8")

        listing, _ = await request(client, "files.list", {"bot_id": bot["id"], "path": ""})
        names = {entry["name"].casefold() for entry in ok(listing)["entries"]}
        assert "visible.md" in names
        assert {".sevn", ".env", ".env.local"}.isdisjoint(names)

        for method, path in (
            ("files.list", ".SeVn"),
            ("files.read", ".SeVn/note.md"),
            ("files.read", ".EnV"),
            ("files.read", ".ENV.LoCaL"),
        ):
            frame, _ = await request(client, method, {"bot_id": bot["id"], "path": path})
            error = error_body(frame)
            assert error["code"] == "path_outside_workspace"
            assert error["message"] == "path is outside the workspace"


async def test_files_upload_stores_in_workspace_with_limits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import base64

    from sevn.api import files as files_api

    load_modules("sevn.http")

    async with connected(tmp_path, monkeypatch) as (_, client):
        created, _ = await request(
            client, "bots.create", {"name": "Shares", "op_id": mint_id("op_")}
        )
        bot = ok(created)
        workspace = Path(str(bot["workspace_path"]))
        payload = base64.b64encode(b"shared text").decode("ascii")
        frame, _ = await request(
            client,
            "files.upload",
            {
                "bot_id": bot["id"],
                "name": "../../report.txt",
                "mime": "text/plain",
                "data": payload,
                "op_id": mint_id("op_"),
            },
        )
        result = ok(frame)
        assert result["size"] == len(b"shared text")
        assert result["attachment_id"].startswith("att_")
        assert result["path"] == f"shared/{result['attachment_id']}/report.txt"
        written = workspace / result["path"]
        assert written.read_bytes() == b"shared text"

        bad, _ = await request(
            client,
            "files.upload",
            {
                "bot_id": bot["id"],
                "name": "x.txt",
                "mime": "text/plain",
                "data": "not base64!",
                "op_id": mint_id("op_"),
            },
        )
        assert error_body(bad)["code"] == "invalid_params"

        capped, _ = await request(
            client,
            "files.upload",
            {
                "bot_id": bot["id"],
                "name": "capped.bin",
                "mime": "application/octet-stream",
                "data": base64.b64encode(b"x" * (128 * 1024 + 1)).decode("ascii"),
                "op_id": mint_id("op_"),
            },
        )
        capped_error = error_body(capped)
        assert capped_error["code"] == "file_too_large"
        assert "files.upload_begin" in capped_error["message"]

        monkeypatch.setattr(files_api, "_MAX_UPLOAD_BYTES", 4)
        too_big, _ = await request(
            client,
            "files.upload",
            {
                "bot_id": bot["id"],
                "name": "x.txt",
                "mime": "text/plain",
                "data": base64.b64encode(b"12345").decode("ascii"),
                "op_id": mint_id("op_"),
            },
        )
        assert error_body(too_big)["code"] == "file_too_large"


async def test_files_concurrent_upload_begin_reserves_device_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.api import files as files_api
    from sevn.domain.bots import BotService
    from support.memory import handshake

    load_modules("sevn.http")
    async with connected(tmp_path, monkeypatch) as (host, client):
        second_client, _ = host.open()
        await handshake(second_client, host.token)
        created, _ = await request(
            client, "bots.create", {"name": "Concurrent", "op_id": mint_id("op_")}
        )
        bot = ok(created)
        monkeypatch.setattr(files_api, "MAX_UPLOADS_PER_DEVICE", 1)
        original_get = BotService.get

        async def slow_get(self: object, bot_id: str) -> object:
            await asyncio.sleep(0.05)
            return await original_get(self, bot_id)

        monkeypatch.setattr(BotService, "get", slow_get)
        params = [
            {
                "bot_id": bot["id"],
                "name": f"c{index}.bin",
                "mime": "application/octet-stream",
                "op_id": mint_id("op_"),
            }
            for index in range(2)
        ]
        (first, _), (second, _) = await asyncio.gather(
            request(client, "files.upload_begin", params[0]),
            request(second_client, "files.upload_begin", params[1]),
        )
        frames = [first, second]
        successes = [frame for frame in frames if "r" in frame]
        assert len(successes) == 1, frames
        errors = [error_body(frame)["code"] for frame in frames if "e" in frame]
        assert errors == ["rate_limited"]
        files_api._discard(ok(successes[0])["upload_id"])


async def test_files_upload_begin_cancellation_releases_reservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from sevn.api import files as files_api
    from sevn.contracts.methods import FilesUploadBeginParams
    from sevn.domain.bots import BotService

    load_modules("sevn.http")
    files_api._PENDING.clear()
    started = asyncio.Event()
    release = asyncio.Event()

    async def blocked_get(_self: object, _bot_id: str) -> object:
        started.set()
        await release.wait()
        return SimpleNamespace(workspace_path=str(tmp_path))

    monkeypatch.setattr(BotService, "get", blocked_get)
    ctx = SimpleNamespace(loopback=True, device_id=None)
    params = FilesUploadBeginParams(
        bot_id="bot_cancel", name="cancel.bin", mime="application/octet-stream"
    )
    task = asyncio.create_task(files_api.upload_begin(ctx, params))
    await started.wait()
    assert len(files_api._PENDING) == 1, "upload_begin must reserve before the bot lookup"
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert files_api._PENDING == {}, "cancelled upload_begin must release its reservation"
    release.set()


async def test_files_chunked_upload_begin_append_finish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import base64

    load_modules("sevn.http")
    async with connected(tmp_path, monkeypatch) as (_, client):
        created, _ = await request(
            client, "bots.create", {"name": "Chunks", "op_id": mint_id("op_")}
        )
        bot = ok(created)
        workspace = Path(str(bot["workspace_path"]))
        begin, _ = await request(
            client,
            "files.upload_begin",
            {
                "bot_id": bot["id"],
                "name": "photo.jpg",
                "mime": "image/jpeg",
                "size": 5,
                "op_id": mint_id("op_"),
            },
        )
        started = ok(begin)
        upload_id = started["upload_id"]
        assert started["received"] == 0 and started["chunk_size"] > 0
        for offset, chunk in enumerate((b"ab", b"cde")):
            res, _ = await request(
                client,
                "files.upload_append",
                {
                    "upload_id": upload_id,
                    "data": base64.b64encode(chunk).decode("ascii"),
                    "op_id": mint_id("op_"),
                },
            )
            assert ok(res)["received"] == (2 if offset == 0 else 5)
        done, _ = await request(
            client,
            "files.upload_finish",
            {"upload_id": upload_id, "op_id": mint_id("op_")},
        )
        result = ok(done)
        assert result["size"] == 5
        assert result["path"] == f"shared/{result['attachment_id']}/photo.jpg"
        assert (workspace / result["path"]).read_bytes() == b"abcde"
        # A finished id is gone; unfinished uploads are cleaned up on expiry.
        again, _ = await request(
            client,
            "files.upload_finish",
            {"upload_id": upload_id, "op_id": mint_id("op_")},
        )
        assert error_body(again)["code"] == "not_found"


async def test_files_chunked_upload_limits_and_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import base64

    from sevn.api import files as files_api

    load_modules("sevn.http")
    async with connected(tmp_path, monkeypatch) as (_, client):
        created, _ = await request(
            client, "bots.create", {"name": "Limits", "op_id": mint_id("op_")}
        )
        bot = ok(created)
        workspace = Path(str(bot["workspace_path"]))

        # Per-device concurrent upload limit.
        monkeypatch.setattr(files_api, "MAX_UPLOADS_PER_DEVICE", 1)
        first, _ = await request(
            client,
            "files.upload_begin",
            {
                "bot_id": bot["id"],
                "name": "a.bin",
                "mime": "application/octet-stream",
                "op_id": mint_id("op_"),
            },
        )
        first_id = ok(first)["upload_id"]
        second, _ = await request(
            client,
            "files.upload_begin",
            {
                "bot_id": bot["id"],
                "name": "b.bin",
                "mime": "application/octet-stream",
                "op_id": mint_id("op_"),
            },
        )
        assert error_body(second)["code"] == "rate_limited"
        monkeypatch.setattr(files_api, "MAX_UPLOADS_PER_DEVICE", 4)

        # Expired unfinished uploads are discarded and cannot complete.
        monkeypatch.setattr(files_api, "UPLOAD_TTL_SECONDS", 0)
        expired, _ = await request(
            client,
            "files.upload_append",
            {"upload_id": first_id, "data": "", "op_id": mint_id("op_")},
        )
        assert error_body(expired)["code"] == "not_found"
        monkeypatch.setattr(files_api, "UPLOAD_TTL_SECONDS", 600)

        # Per-device pending byte cap.
        monkeypatch.setattr(files_api, "MAX_PENDING_BYTES_PER_DEVICE", 3)
        too_big, _ = await request(
            client,
            "files.upload_begin",
            {
                "bot_id": bot["id"],
                "name": "c.bin",
                "mime": "application/octet-stream",
                "size": 4,
                "op_id": mint_id("op_"),
            },
        )
        assert error_body(too_big)["code"] == "over_ceiling"
        monkeypatch.setattr(files_api, "MAX_PENDING_BYTES_PER_DEVICE", 64 * 1024 * 1024)

        begin, _ = await request(
            client,
            "files.upload_begin",
            {
                "bot_id": bot["id"],
                "name": "d.bin",
                "mime": "application/octet-stream",
                "size": 5,
                "op_id": mint_id("op_"),
            },
        )
        upload_id = ok(begin)["upload_id"]
        monkeypatch.setattr(files_api, "MAX_CHUNK_BYTES", 2)
        chunk_too_big, _ = await request(
            client,
            "files.upload_append",
            {
                "upload_id": upload_id,
                "data": base64.b64encode(b"abc").decode("ascii"),
                "op_id": mint_id("op_"),
            },
        )
        assert error_body(chunk_too_big)["code"] == "file_too_large"
        after, _ = await request(
            client,
            "files.upload_append",
            {"upload_id": upload_id, "data": "", "op_id": mint_id("op_")},
        )
        assert error_body(after)["code"] == "not_found"

        # Write errors map to protocol errors, never internal, and leave no file behind.
        begin2, _ = await request(
            client,
            "files.upload_begin",
            {
                "bot_id": bot["id"],
                "name": "broken.bin",
                "mime": "application/octet-stream",
                "op_id": mint_id("op_"),
            },
        )
        upload2 = ok(begin2)["upload_id"]

        def fail_write(*_args: object, **_kwargs: object) -> object:
            raise OSError(28, "No space left on device")

        monkeypatch.setattr(files_api, "regular_file", fail_write)
        failed, _ = await request(
            client,
            "files.upload_finish",
            {"upload_id": upload2, "op_id": mint_id("op_")},
        )
        body = error_body(failed)
        assert body["code"] == "over_ceiling"
        assert "storage" in body["message"]
        assert not await asyncio.to_thread(lambda: list(workspace.rglob("broken.bin")))

        begin3, _ = await request(
            client,
            "files.upload_begin",
            {
                "bot_id": bot["id"],
                "name": "blocked.bin",
                "mime": "application/octet-stream",
                "op_id": mint_id("op_"),
            },
        )
        upload3 = ok(begin3)["upload_id"]
        monkeypatch.setattr(
            files_api,
            "regular_file",
            lambda *_a, **_k: (_ for _ in ()).throw(
                __import__("sevn.domain.errors", fromlist=["DomainError"]).DomainError(
                    "path_outside_workspace", "path is outside the workspace"
                )
            ),
        )
        failed_path, _ = await request(
            client,
            "files.upload_finish",
            {"upload_id": upload3, "op_id": mint_id("op_")},
        )
        assert error_body(failed_path)["code"] == "path_outside_workspace"


async def test_files_upload_append_counts_other_uploads_not_declared_twice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import base64

    from sevn.api import files as files_api

    load_modules("sevn.http")
    async with connected(tmp_path, monkeypatch) as (_, client):
        created, _ = await request(
            client, "bots.create", {"name": "Reserve", "op_id": mint_id("op_")}
        )
        bot = ok(created)
        monkeypatch.setattr(files_api, "MAX_PENDING_BYTES_PER_DEVICE", 8)

        declared, _ = await request(
            client,
            "files.upload_begin",
            {
                "bot_id": bot["id"],
                "name": "declared.bin",
                "mime": "application/octet-stream",
                "size": 5,
                "op_id": mint_id("op_"),
            },
        )
        declared_id = ok(declared)["upload_id"]
        other, _ = await request(
            client,
            "files.upload_begin",
            {
                "bot_id": bot["id"],
                "name": "other.bin",
                "mime": "application/octet-stream",
                "op_id": mint_id("op_"),
            },
        )
        other_id = ok(other)["upload_id"]
        # Existing declared upload reserves 5; appending 3 to the other upload fits 5+3=8.
        appended, _ = await request(
            client,
            "files.upload_append",
            {
                "upload_id": other_id,
                "data": base64.b64encode(b"abc").decode("ascii"),
                "op_id": mint_id("op_"),
            },
        )
        assert ok(appended)["received"] == 3
        # One more byte makes 5+4=9, over the device cap, and discards the upload.
        over, _ = await request(
            client,
            "files.upload_append",
            {
                "upload_id": other_id,
                "data": base64.b64encode(b"d").decode("ascii"),
                "op_id": mint_id("op_"),
            },
        )
        assert error_body(over)["code"] == "over_ceiling"
        files_api._discard(declared_id)
        # A declared upload at its own cap can still receive its remaining chunks.
        monkeypatch.setattr(files_api, "MAX_PENDING_BYTES_PER_DEVICE", 5)
        only, _ = await request(
            client,
            "files.upload_begin",
            {
                "bot_id": bot["id"],
                "name": "only.bin",
                "mime": "application/octet-stream",
                "size": 5,
                "op_id": mint_id("op_"),
            },
        )
        only_id = ok(only)["upload_id"]
        chunk, _ = await request(
            client,
            "files.upload_append",
            {
                "upload_id": only_id,
                "data": base64.b64encode(b"abcde").decode("ascii"),
                "op_id": mint_id("op_"),
            },
        )
        assert ok(chunk)["received"] == 5
        files_api._discard(only_id)


async def test_files_expired_upload_cleanup_loop_releases_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    load_modules("sevn.http")
    async with connected(tmp_path, monkeypatch) as (_, client):
        created, _ = await request(
            client, "bots.create", {"name": "Cleanup", "op_id": mint_id("op_")}
        )
        bot = ok(created)
        begin, _ = await request(
            client,
            "files.upload_begin",
            {
                "bot_id": bot["id"],
                "name": "abandoned.bin",
                "mime": "application/octet-stream",
                "op_id": mint_id("op_"),
            },
        )
        upload_id = ok(begin)["upload_id"]
        from sevn.api import files as files_api

        monkeypatch.setattr(files_api, "UPLOAD_TTL_SECONDS", 0)
        task = asyncio.create_task(files_api.upload_cleanup_loop(interval=0.01))
        try:
            for _ in range(100):
                if upload_id not in files_api._PENDING:
                    break
                await asyncio.sleep(0.01)
            assert upload_id not in files_api._PENDING
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task


async def test_files_upload_refuses_read_only_device(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import base64
    import secrets

    from sevn.contracts.frames import Req
    from sevn.protocol.registry import dispatch
    from sevn.protocol.session import Session
    from support.memory import memory_host
    from support.pairing import complete, complete_frame, new_device, owner_client, start_pairing

    async with memory_host(tmp_path, monkeypatch) as host:
        owner = await owner_client(host)
        started = await start_pairing(owner, scope="read_only")
        device = new_device()
        paired = await complete(host, complete_frame(started["ticket"], device))
        bot_res = await _owner_call(owner, "bots.create", {"name": "No write"})
        bot_id = bot_res["id"]
        session = Session.for_test(
            scope="read_only", loopback=False, hub=host.hub, device_id=paired.device_id
        )
        res = await dispatch(
            session,
            Req(
                t="req",
                id="r1",
                m="files.upload",
                p={
                    "bot_id": bot_id,
                    "name": "x.txt",
                    "mime": "text/plain",
                    "data": base64.b64encode(b"x").decode(),
                    "op_id": secrets.token_hex(8),
                },
            ),
        )
        assert res.e is not None and res.e.code == "forbidden"
        res_begin = await dispatch(
            session,
            Req(
                t="req",
                id="r2",
                m="files.upload_begin",
                p={
                    "bot_id": bot_id,
                    "name": "x.txt",
                    "mime": "text/plain",
                    "op_id": secrets.token_hex(8),
                },
            ),
        )
        assert res_begin.e is not None and res_begin.e.code == "forbidden"


async def _owner_call(client: object, method: str, params: dict[str, object]) -> dict[str, object]:
    from support.pairing import call, op_id

    frame = await call(client, method, {**params, "op_id": op_id()})
    assert "r" in frame, frame
    return frame["r"]


def test_files_chunked_upload_twenty_five_mib_over_real_websocket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 25 MiB share is uploaded in host-sized chunks that fit /ws and sevn-link."""
    import base64
    import hashlib

    from support.http_app import running_app
    from support.routines import open_rpc, rpc

    def ok_rpc(ws: object, method: str, **params: object) -> dict[str, object]:
        frame = rpc(ws, method, **params)
        assert "r" in frame, frame
        return frame["r"]

    chunk = bytes((index * 31 + 7) % 251 for index in range(128 * 1024))
    total_chunks = 200
    assert len(chunk) * total_chunks == 25 * 1024 * 1024
    monkeypatch.setenv("SEVN_WORKSPACES", str(tmp_path / "workspaces"))
    with running_app(tmp_path, monkeypatch) as (_app, token, client):
        with client.websocket_connect("/ws") as ws:
            open_rpc(ws, token)
            bot = ok_rpc(ws, "bots.create", name="Photo")
            begin = ok_rpc(
                ws,
                "files.upload_begin",
                bot_id=bot["id"],
                name="big-photo.jpg",
                mime="image/jpeg",
                size=25 * 1024 * 1024,
            )
            upload_id = begin["upload_id"]
            for index in range(total_chunks):
                params = {
                    "upload_id": upload_id,
                    "data": base64.b64encode(chunk).decode("ascii"),
                    "op_id": f"op_chunk_{index}",
                }
                assert json_dumps_size(params) < 256 * 1024
                result = ok_rpc(ws, "files.upload_append", **params)
                assert result["received"] == (index + 1) * len(chunk)
            finished = ok_rpc(ws, "files.upload_finish", upload_id=upload_id)
            assert finished["size"] == 25 * 1024 * 1024
            stored = Path(str(tmp_path / "workspaces")) / finished["path"]
            # The workspace path is under SEVN_WORKSPACES/<bot>/shared/...
            matches = list((tmp_path / "workspaces").rglob("big-photo.jpg"))
            assert len(matches) == 1
            digest = hashlib.sha256()
            with matches[0].open("rb") as handle:
                while True:
                    block = handle.read(1024 * 1024)
                    if not block:
                        break
                    digest.update(block)
            assert digest.digest() == hashlib.sha256(chunk * total_chunks).digest()
            assert stored.name == "big-photo.jpg"


def json_dumps_size(value: object) -> int:
    import json

    return len(json.dumps(value))
