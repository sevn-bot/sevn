"""Read-only reviewer subprocess, publication and test configuration boundaries."""

import importlib.util
from pathlib import Path
from unittest.mock import Mock

import pytest
from support.botcore import arm_configured, secrets_toml

ROOT = Path(__file__).resolve().parents[3]
SPEC = importlib.util.spec_from_file_location(
    "reviewer", ROOT / ".github/scripts/mergecraft_sdk_review.py"
)
assert SPEC and SPEC.loader
reviewer = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(reviewer)


def test_git_gets_no_credentials(monkeypatch, tmp_path):
    run = Mock()
    run.return_value.stdout = b""
    monkeypatch.setattr(reviewer.subprocess, "run", run)
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic")
    monkeypatch.setenv("GITHUB_TOKEN", "synthetic")
    reviewer._changed_files(tmp_path, "base", "head")
    reviewer._file_diff(tmp_path, "base", "head", "a.py")
    reviewer._head_file_lines(tmp_path, "head", "a.py")
    assert run.call_count == 3
    for call in run.call_args_list:
        assert call.args[0][0] == "/usr/bin/git"
        assert set(call.kwargs["env"]) == {"PATH", "GIT_CONFIG_NOSYSTEM", "GIT_CONFIG_GLOBAL"}


def test_publication_rejects_redirects(monkeypatch):
    connection = Mock()
    monkeypatch.setattr(reviewer, "HTTPSConnection", connection)
    monkeypatch.setenv("GITHUB_TOKEN", "synthetic")
    connection.return_value.getresponse.return_value.status = 302
    with pytest.raises(RuntimeError, match="302"):
        reviewer._github("POST", "/repos/sevn-bot/sevn/check-runs", {})
    connection.assert_called_once_with("api.github.com", timeout=30)
    connection.return_value.request.assert_called_once()
    connection.return_value.close.assert_called_once()


def test_backend_configuration_excludes_secret_values(monkeypatch, tmp_path):
    arm_configured(monkeypatch, tmp_path, secrets_toml())
    config = tmp_path / "config.toml"
    assert config.stat().st_mode & 0o077 == 0
    with pytest.raises(ValueError, match="selector"):
        arm_configured(monkeypatch, tmp_path, secrets_toml('token = "synthetic"'))
    assert config.read_text() == secrets_toml()
