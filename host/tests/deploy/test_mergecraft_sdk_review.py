"""The backup pull-request reviewer's git, model and GitHub boundaries, without a network."""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

_SCRIPT = Path(__file__).resolve().parents[3] / ".github/scripts/mergecraft_sdk_review.py"
_SPEC = importlib.util.spec_from_file_location("mergecraft_sdk_review", _SCRIPT)
assert _SPEC and _SPEC.loader
review = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(review)

_CONTENT = "one\ntwo words\n\nlast, no newline"


_ODD_NAMES = [
    "évil.py",
    "with space.py",
    'quo"te.py',
    "back\\slash.py",
    "new\nline.py",
    "carriage\rreturn.py",
    "tab\there.py",
    ":(exclude)a.py",
]


def _quoted(name: str) -> str:
    """``name`` in the quoted form fast-import reads, which allows any byte."""
    return '"' + "".join(f"\\{byte:03o}" for byte in os.fsencode(name)) + '"'


class Repo:
    """A repository written with ``git fast-import``: commits only, nothing checked out."""

    def __init__(self, root: Path) -> None:
        self.root = root
        root.mkdir()
        subprocess.run(["/usr/bin/git", "init", "-q"], cwd=root, check=True)

    def commit(
        self, files: dict[str, bytes], parent: str | None = None, delete: tuple[str, ...] = ()
    ) -> str:
        """Commit ``files`` on top of ``parent``, without ``delete``, and return the commit id."""
        stream = b"commit refs/heads/made\ncommitter t <t@example.invalid> 0 +0000\ndata 0\n"
        if parent is not None:
            stream += f"from {parent}\n".encode()
        for name in delete:
            stream += f"D {_quoted(name)}\n".encode()
        for name, data in files.items():
            stream += f"M 100644 inline {_quoted(name)}\ndata {len(data)}\n".encode()
            stream += data + b"\n"
        subprocess.run(
            ["/usr/bin/git", "fast-import", "--quiet", "--force"],
            cwd=self.root,
            check=True,
            input=stream,
        )
        return subprocess.run(
            ["/usr/bin/git", "rev-parse", "refs/heads/made"],
            cwd=self.root,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    return Repo(tmp_path / "repo")


# --- git ---------------------------------------------------------------------


def test_changed_files_and_one_files_diff(repo: Repo) -> None:
    base = repo.commit({"a.py": b"old\n", "b.py": b"same\n"})
    head = repo.commit({"a.py": b"new\n", "b.bin": b"\x00\x01", "CHANGELOG.md": b"ignored\n"}, base)
    assert review._changed_files(repo.root, base, head) == [
        {"path": "a.py", "added": 1, "deleted": 1, "binary": False},
        {"path": "b.bin", "added": None, "deleted": None, "binary": True},
    ]
    patch = review._file_diff(repo.root, base, head, "a.py")
    assert "-old\n+new\n" in patch
    assert "b.bin" not in patch


@pytest.mark.parametrize("name", _ODD_NAMES)
def test_an_unusual_file_name_does_not_hide_the_change(repo: Repo, name: str) -> None:
    base = repo.commit({"a.py": b"old\n", name: b"old\n"})
    head = repo.commit({"a.py": b"new\n", name: b"hidden\n"}, base)
    paths = [row["path"] for row in review._changed_files(repo.root, base, head)]
    assert sorted(paths) == sorted(["a.py", name])
    patch = review._file_diff(repo.root, base, head, name)
    assert "-old\n+hidden\n" in patch
    assert "+new" not in patch
    assert review._head_file_lines(repo.root, head, name) == ["hidden"]


def test_a_rename_is_a_deletion_and_an_addition(repo: Repo) -> None:
    base = repo.commit({"old.py": b"same\n"})
    head = repo.commit({"renommé.py": b"same\n"}, base, delete=("old.py",))
    assert review._changed_files(repo.root, base, head) == [
        {"path": "old.py", "added": 0, "deleted": 1, "binary": False},
        {"path": "renommé.py", "added": 1, "deleted": 0, "binary": False},
    ]
    assert "-same\n" in review._file_diff(repo.root, base, head, "old.py")
    assert "+same\n" in review._file_diff(repo.root, base, head, "renommé.py")


def test_a_name_that_is_not_utf8_stops_the_review(repo: Repo) -> None:
    base = repo.commit({"a.py": b"old\n"})
    head = repo.commit({os.fsdecode(b"\xe9vil.py"): b"hidden\n"}, base)
    with pytest.raises(UnicodeDecodeError):
        review._changed_files(repo.root, base, head)


def test_diff_starts_at_the_merge_base(repo: Repo) -> None:
    fork = repo.commit({"a.py": b"old\n"})
    head = repo.commit({"a.py": b"new\n"}, fork)
    base = repo.commit({"only_on_base.py": b"later\n"}, fork)
    assert [row["path"] for row in review._changed_files(repo.root, base, head)] == ["a.py"]


def test_revision_cannot_become_a_git_option(repo: Repo, tmp_path: Path) -> None:
    head = repo.commit({"a.py": b"old\n"})
    target = tmp_path / "written"
    with pytest.raises(subprocess.CalledProcessError):
        review._changed_files(repo.root, f"--output={target}", head)
    assert not list(tmp_path.glob("written*"))


def test_diff_runs_no_program_from_git_config(repo: Repo, tmp_path: Path) -> None:
    base = repo.commit({"a.py": b"old\n"})
    head = repo.commit({"a.py": b"new\n"}, base)
    (repo.root / ".gitattributes").write_text("*.py diff=evil\n", encoding="utf-8")
    marker = tmp_path / "ran"
    with (repo.root / ".git/config").open("a", encoding="utf-8") as config:
        config.write(f'[diff]\n\texternal = "touch {marker}; :"\n')
        config.write(f'[diff "evil"]\n\ttextconv = "touch {marker}; cat"\n')
    assert "-old\n+new\n" in review._file_diff(repo.root, base, head, "a.py")
    assert not marker.exists()


@pytest.mark.parametrize("name", ["src/a.py", "with space.txt", "blob 12 missing", "-p", "é.txt"])
def test_reads_a_file_at_head_not_in_the_worktree(repo: Repo, name: str) -> None:
    head = repo.commit({name: _CONTENT.encode()})
    path = repo.root / name
    path.parent.mkdir(exist_ok=True)
    path.write_text("changed later", encoding="utf-8")
    assert review._head_file_lines(repo.root, head, name) == _CONTENT.splitlines()


@pytest.mark.parametrize(
    ("path", "error"),
    [
        ("absent.py", "does not exist"),
        ("src", "is a tree, not a file"),
        ("image.bin", "is binary"),
        ("latin.txt", "is not UTF-8 text"),
        ("big.txt", "is larger than"),
        ("../etc/passwd", "is not a repository-relative path"),
        ("/etc/passwd", "is not a repository-relative path"),
        ("", "is not a repository-relative path"),
        # One request per call: neither a newline nor a NUL may start a second one, and the
        # echo of an unknown path may not pass for the reply to a known one.
        ("absent.py\nmade:src/a.py", "does not exist"),
        ("absent.py\0made:src/a.py", "is not a repository-relative path"),
        ("x blob 5\nhello", "does not exist"),
    ],
)
def test_unreadable_paths_are_errors(repo: Repo, path: str, error: str) -> None:
    head = repo.commit(
        {
            "src/a.py": b"a\n",
            "image.bin": b"\x00\x01",
            "latin.txt": b"\xe9\n",
            "big.txt": b"x" * (review.MAX_FILE_BYTES + 1),
        }
    )
    result = review._head_file_lines(repo.root, head, path)
    assert isinstance(result, str)
    assert error in result


def test_a_line_break_in_a_name_stays_in_its_table_cell() -> None:
    assert review._md_cell("a\r\nb|c") == "a  b\\|c"


# --- model failures ----------------------------------------------------------


class _AgentsError(Exception):
    pass


class _OpenAIError(Exception):
    pass


def _review_failing_with(
    error: Exception, repo: Repo, out: Path, monkeypatch: pytest.MonkeyPatch
) -> int:
    def run_sync(*_args: Any, **_kwargs: Any) -> None:
        raise error

    fakes = {
        "agents": {"AgentsException": _AgentsError, "Runner": SimpleNamespace(run_sync=run_sync)},
        "openai": {"OpenAIError": _OpenAIError},
        "mergecraft": {},
        "mergecraft.agents_sdk": {},
        "mergecraft.agents_sdk.guardrails": {"filter_guarded_findings": None},
    }
    for name, members in fakes.items():
        module = ModuleType(name)
        vars(module).update(members)
        monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.setattr(review, "_build_agent", lambda *_args: (None, "a-model"))
    base = repo.commit({"a.py": b"old\n"})
    head = repo.commit({"a.py": b"new\n"}, base)
    return review._review(
        argparse.Namespace(repo=repo.root, base=base, head=head, pr="1", title="t", out=out)
    )


@pytest.mark.parametrize("error", [_AgentsError("private"), _OpenAIError("private")])
def test_sdk_and_api_failures_are_reported_without_their_text(
    error: Exception, repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "report.json"
    assert _review_failing_with(error, repo, out, monkeypatch) == 1
    report = json.loads(out.read_text(encoding="utf-8"))
    assert report["status"] == "error"
    assert report["reason"] == f"{type(error).__name__} during review"


def test_any_other_failure_still_ends_in_a_failed_check(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "report.json"
    with pytest.raises(KeyError):
        _review_failing_with(KeyError("bug"), repo, out, monkeypatch)
    assert not out.exists()

    posted: list[dict[str, Any]] = []
    monkeypatch.setattr(review, "_github", lambda _method, _path, payload: posted.append(payload))
    monkeypatch.setenv("GITHUB_REPOSITORY", "example/repo")
    assert review._post(argparse.Namespace(report=out, pr="1", head_sha="a" * 40)) == 1
    assert posted[-1]["conclusion"] == "failure"


# --- GitHub ------------------------------------------------------------------


def test_token_goes_to_github_over_https_only(monkeypatch: pytest.MonkeyPatch) -> None:
    connection = Mock()
    connection.return_value.getresponse.return_value.status = 201
    monkeypatch.setattr(review, "HTTPSConnection", connection)
    monkeypatch.setenv("GITHUB_TOKEN", "token")
    monkeypatch.setenv("GITHUB_API_URL", "file:///etc")
    review._github("POST", "/repos/example/repo/check-runs", {"name": "mergecraft"})
    connection.assert_called_once_with("api.github.com", timeout=30)
    (request,) = connection.return_value.request.call_args_list
    assert request.args == ("POST", "/repos/example/repo/check-runs")
    assert json.loads(request.kwargs["body"]) == {"name": "mergecraft"}
    assert request.kwargs["headers"]["Authorization"] == "Bearer token"
