"""Settings toml source and the session queue default."""

from __future__ import annotations

from pathlib import Path

import pytest


def test_config_toml_overrides_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SEVN_HOME", str(tmp_path))
    (tmp_path / "config.toml").write_text(
        "[protocol]\nsession_queue_limit = 5\n",
        encoding="utf-8",
    )
    from sevn.config import Settings

    assert Settings.load().protocol.session_queue_limit == 5


def test_session_queue_limit_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SEVN_HOME", str(tmp_path))
    monkeypatch.delenv("SEVN_PROTOCOL__SESSION_QUEUE_LIMIT", raising=False)
    from sevn.config import Settings

    assert Settings.load().protocol.session_queue_limit == 1000


def test_invalid_config_names_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SEVN_HOME", str(tmp_path))
    (tmp_path / "config.toml").write_text(
        '[protocol]\nsession_queue_limit = "x"\n',
        encoding="utf-8",
    )
    from sevn.config import Settings
    from sevn.errors import ConfigError

    with pytest.raises(ConfigError) as exc:
        Settings.load()
    assert "protocol.session_queue_limit" in str(exc.value)


_W2 = pytest.mark.xfail(strict=False, reason="green after W2")


@_W2
def test_recall_defaults(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SEVN_HOME", str(tmp_path))
    from sevn.config import Settings

    memory = Settings.load().memory
    assert memory.model_dump() == {
        "pinned_budget": 4096,
        "recall_mode": "retrieved",
        "recall_whole_budget": 4096,
        "recall_top_k": 5,
        "recall_turn_budget": 1024,
        "recall_min_terms": 2,
        "recall_fallback_k": 3,
        "history_recall": True,
        "history_recall_scope": "thread",
        "history_recall_top_k": 4,
        "history_recall_budget": 2048,
    }


@pytest.mark.parametrize(
    ("line", "key"),
    [
        ('recall_mode = "some"', "recall_mode"),
        ("recall_whole_budget = -1", "recall_whole_budget"),
        ("recall_top_k = -1", "recall_top_k"),
        ("recall_turn_budget = -1", "recall_turn_budget"),
        ("recall_min_terms = 0", "recall_min_terms"),
        ("recall_fallback_k = -1", "recall_fallback_k"),
        pytest.param('history_recall_scope = "host"', "history_recall_scope", marks=_W2),
        pytest.param("history_recall_top_k = -1", "history_recall_top_k", marks=_W2),
        pytest.param("history_recall_top_k = 21", "history_recall_top_k", marks=_W2),
        pytest.param("history_recall_budget = -1", "history_recall_budget", marks=_W2),
    ],
)
def test_invalid_recall_setting_names_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, line: str, key: str
) -> None:
    monkeypatch.setenv("SEVN_HOME", str(tmp_path))
    (tmp_path / "config.toml").write_text(f"[memory]\n{line}\n", encoding="utf-8")
    from sevn.config import Settings
    from sevn.errors import ConfigError

    with pytest.raises(ConfigError) as exc:
        Settings.load()
    assert f"memory.{key}" in str(exc.value)
