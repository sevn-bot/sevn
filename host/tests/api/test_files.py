"""The right-hand Files panel goes through scoped, bounded protocol reads."""

from pathlib import Path

import pytest
from support.chat import connected, error_body, mint_id, ok, request

pytestmark = pytest.mark.xfail(strict=False, reason="green after W3")


async def test_files_list_read_and_size_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sevn.http  # noqa: F401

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
    import sevn.http  # noqa: F401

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
    import sevn.http  # noqa: F401
    from support.canary import canary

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
