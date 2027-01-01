"""The right-hand Files panel goes through scoped, bounded protocol reads."""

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
