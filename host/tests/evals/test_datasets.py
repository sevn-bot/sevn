"""Agent datasets (plan 0095 D1): loading, the three locations, and the secret refusal.

Contract under test: ``sevn.evals.datasets`` (``load_dataset``, ``discover``,
``skill_roots``) and ``sevn.evals.errors.DatasetError``. See
``.ignorelocal/test-plans/0095-agent-evals.md``.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from support.botcore import arm_configured
from support.evals import bot_datasets, fake_key, write_dataset
from support.repo import repo_root

W2 = pytest.mark.xfail(strict=False, reason="green after W2")

_SMOKE = """\
cases:
  - name: says_done
    inputs:
      text: Reply with the word done.
      attachments: []
      setup:
        files:
          notes/todo.txt: buy milk
      allow_tools: [shell]
    expected_output: done
    metadata:
      tags: [smoke]
      timeout_s: 120
    evaluators:
      - Contains: done
  - name: plain
    inputs:
      text: Say hello.
evaluators:
  - FinishedWithin: 300
"""

_EVERY_EVALUATOR = """\
cases:
  - name: one
    inputs:
      text: hi
evaluators:
  - Contains: done
  - Regex: '^ok'
  - FileExists: out.txt
  - FileContains:
      path: out.txt
      value: hi
  - ToolCalled:
      name: shell
      min: 1
      max: 2
  - NoToolCalled: browser
  - FinishedWithin: 60
  - CostBelow: 0.05
  - LLMJudge:
      rubric: Is the reply correct?
  - JevJudge:
      rubric: Is the reply correct?
"""

_PERSONAL = (
    re.compile(r"/Users/[^/\s]+"),
    re.compile(r"/home/[^/\s]+"),
    re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"),
    re.compile(r"sk-[A-Za-z0-9_-]{8,}"),
    re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"),
)


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    arm_configured(monkeypatch, tmp_path)
    return tmp_path


# --- loading ------------------------------------------------------------------------


@W2
def test_load_dataset_reads_inputs_metadata_and_evaluators(home: Path) -> None:
    from sevn.evals import evaluators
    from sevn.evals.datasets import load_dataset

    path = write_dataset(home / "suites" / "smoke.yaml", _SMOKE)
    loaded = load_dataset(path)
    assert loaded.name == "smoke"
    assert loaded.path == path
    assert loaded.online is False
    cases = loaded.dataset.cases
    assert [case.name for case in cases] == ["says_done", "plain"]
    first = cases[0]
    assert first.inputs.text == "Reply with the word done."
    assert first.inputs.attachments == []
    assert first.inputs.setup.files == {"notes/todo.txt": "buy milk"}
    assert first.inputs.allow_tools == ["shell"]
    assert first.expected_output == "done"
    assert first.metadata.tags == ["smoke"]
    assert first.metadata.timeout_s == 120
    assert [type(item) for item in first.evaluators] == [evaluators.Contains]
    assert [type(item) for item in loaded.dataset.evaluators] == [evaluators.FinishedWithin]


@W2
def test_optional_inputs_take_defaults(home: Path) -> None:
    from sevn.evals.datasets import load_dataset

    loaded = load_dataset(write_dataset(home / "smoke.yaml", _SMOKE))
    plain = loaded.dataset.cases[1]
    assert plain.inputs.text == "Say hello."
    assert plain.inputs.attachments == []
    assert plain.inputs.setup.files == {}
    assert plain.inputs.allow_tools == []
    assert plain.metadata is None or plain.metadata.timeout_s <= 600


@W2
def test_every_d2_evaluator_name_loads_as_the_sevn_class(home: Path) -> None:
    from sevn.evals import evaluators
    from sevn.evals.datasets import load_dataset

    loaded = load_dataset(write_dataset(home / "all.yaml", _EVERY_EVALUATOR))
    found = loaded.dataset.evaluators
    assert [type(item) for item in found] == [
        evaluators.Contains,
        evaluators.Regex,
        evaluators.FileExists,
        evaluators.FileContains,
        evaluators.ToolCalled,
        evaluators.NoToolCalled,
        evaluators.FinishedWithin,
        evaluators.CostBelow,
        evaluators.LLMJudge,
        evaluators.JevJudge,
    ]
    tool = found[4]
    assert (tool.name, tool.min, tool.max) == ("shell", 1, 2)
    assert found[3].path == "out.txt"
    assert found[3].value == "hi"
    assert found[7].usd == pytest.approx(0.05)


@W2
def test_online_flag_is_read_from_the_dataset_level(home: Path) -> None:
    from sevn.evals.datasets import load_dataset

    text = "online: true\n" + _SMOKE
    loaded = load_dataset(write_dataset(home / "live.yaml", text))
    assert loaded.online is True
    assert [case.name for case in loaded.dataset.cases] == ["says_done", "plain"]


# --- invalid datasets ----------------------------------------------------------------


@W2
@pytest.mark.parametrize(
    ("label", "text"),
    [
        ("timeout_above_600", _SMOKE.replace("timeout_s: 120", "timeout_s: 601")),
        ("timeout_zero", _SMOKE.replace("timeout_s: 120", "timeout_s: 0")),
        ("missing_text", "cases:\n  - name: x\n    inputs:\n      attachments: []\n"),
        (
            "unknown_evaluator",
            "cases:\n  - name: x\n    inputs: {text: hi}\nevaluators:\n  - NotAnEvaluator: 1\n",
        ),
        ("setup_escapes_workspace", _SMOKE.replace("notes/todo.txt", "../../escape.txt")),
        ("setup_absolute_path", _SMOKE.replace("notes/todo.txt", "/var/escape.txt")),
        ("not_yaml", "cases: [\n"),
    ],
)
def test_invalid_dataset_is_refused(home: Path, label: str, text: str) -> None:
    from sevn.evals.datasets import load_dataset
    from sevn.evals.errors import DatasetError, EvalsError

    path = write_dataset(home / f"{label}.yaml", text)
    with pytest.raises(DatasetError) as caught:
        load_dataset(path)
    assert isinstance(caught.value, EvalsError)
    assert caught.value.code == "invalid_dataset"
    assert f"{label}.yaml" in caught.value.message


@W2
def test_missing_file_is_refused(home: Path) -> None:
    from sevn.evals.datasets import load_dataset
    from sevn.evals.errors import DatasetError

    with pytest.raises(DatasetError) as caught:
        load_dataset(home / "absent.yaml")
    assert caught.value.code == "invalid_dataset"


# --- K-CANARY: secret_in_dataset -----------------------------------------------------


def _with_value(where: str, value: str) -> str:
    texts = {
        "inputs.text": _SMOKE.replace("Reply with the word done.", f"Use {value} now."),
        "setup.files": _SMOKE.replace("buy milk", f"token={value}"),
        "expected_output": _SMOKE.replace("expected_output: done", f"expected_output: {value}"),
        "case_evaluator": _SMOKE.replace("- Contains: done", f"- Contains: {value}"),
        "dataset_evaluator": _SMOKE + f"  - Contains: {value}\n",
        "metadata.tags": _SMOKE.replace("tags: [smoke]", f"tags: [smoke, {value}]"),
        "attachments": _SMOKE.replace("attachments: []", f"attachments: [{value}]"),
    }
    return texts[where]


_LOCATIONS = (
    "inputs.text",
    "setup.files",
    "expected_output",
    "case_evaluator",
    "dataset_evaluator",
    "metadata.tags",
    "attachments",
)


@W2
@pytest.mark.parametrize("where", _LOCATIONS)
def test_registered_secret_in_dataset_is_refused(home: Path, where: str) -> None:
    from sevn.evals.datasets import load_dataset
    from sevn.evals.errors import DatasetError
    from support.canary import canary

    with canary() as probe:
        path = write_dataset(home / "leaky.yaml", _with_value(where, probe.value))
        with pytest.raises(DatasetError) as caught:
            load_dataset(path)
        assert caught.value.code == "secret_in_dataset"
        assert "leaky.yaml" in caught.value.message
        assert probe.value not in str(caught.value)
        assert probe.value not in caught.value.message
        probe.assert_absent(probe.value)


@W2
@pytest.mark.parametrize(
    "key",
    [
        fake_key("sk-ant-"),
        fake_key("sk-"),
        "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2",
        "AKIA" + "ABCDEFGHIJKLMNOP",
    ],
    ids=["anthropic", "openai", "github", "aws"],
)
def test_key_shaped_value_in_dataset_is_refused(home: Path, key: str) -> None:
    from sevn.evals.datasets import load_dataset
    from sevn.evals.errors import DatasetError

    path = write_dataset(home / "keyed.yaml", _with_value("setup.files", key))
    with pytest.raises(DatasetError) as caught:
        load_dataset(path)
    assert caught.value.code == "secret_in_dataset"
    assert key not in str(caught.value)


@W2
def test_clean_dataset_with_secret_like_words_still_loads(home: Path) -> None:
    from sevn.evals.datasets import load_dataset

    text = _SMOKE.replace("Reply with the word done.", "Explain what an API key is.")
    assert load_dataset(write_dataset(home / "words.yaml", text)).name == "words"


# --- the three locations ---------------------------------------------------------------


def _skill_root(tmp_path: Path, name: str, monkeypatch: pytest.MonkeyPatch) -> Path:
    from sevn.evals import datasets

    root = tmp_path / "skill-roots"
    write_dataset(root / name / "evals" / "basics.yaml", _SMOKE)
    write_dataset(root / name / "SKILL.md", f"---\nname: {name}\ndescription: test\n---\n")
    monkeypatch.setattr(datasets, "skill_roots", lambda: [root])
    return root


@W2
def test_discover_finds_bundled_bot_and_skill_datasets(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.evals.datasets import discover

    write_dataset(bot_datasets(home, "bot_alpha") / "inbox.yaml", _SMOKE)
    write_dataset(bot_datasets(home, "bot_beta") / "other.yaml", _SMOKE)
    _skill_root(tmp_path, "pdf-tools", monkeypatch)
    found = discover()
    by_source = {(ref.source, ref.name, ref.owner) for ref in found}
    assert ("bot", "inbox", "bot_alpha") in by_source
    assert ("bot", "other", "bot_beta") in by_source
    assert ("skill", "basics", "pdf-tools") in by_source
    bundled = [ref for ref in found if ref.source == "bundled"]
    assert bundled, "W2 ships at least one bundled example suite in host/evals/agents/"
    agents_dir = repo_root() / "host" / "evals" / "agents"
    for ref in bundled:
        assert ref.path.parent == agents_dir
        assert ref.owner is None


@W2
def test_discover_for_one_bot_keeps_bundled_and_drops_other_bots(home: Path) -> None:
    from sevn.evals.datasets import discover

    write_dataset(bot_datasets(home, "bot_alpha") / "inbox.yaml", _SMOKE)
    write_dataset(bot_datasets(home, "bot_beta") / "other.yaml", _SMOKE)
    found = discover(bot_id="bot_alpha")
    owners = {ref.owner for ref in found if ref.source == "bot"}
    assert owners == {"bot_alpha"}
    assert any(ref.source == "bundled" for ref in found)


@W2
def test_discover_for_one_skill_returns_only_that_skill(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.evals.datasets import discover

    root = _skill_root(tmp_path, "pdf-tools", monkeypatch)
    write_dataset(root / "calendar" / "evals" / "dates.yaml", _SMOKE)
    write_dataset(bot_datasets(home, "bot_alpha") / "inbox.yaml", _SMOKE)
    found = discover(skill="pdf-tools")
    assert [(ref.source, ref.name, ref.owner) for ref in found] == [
        ("skill", "basics", "pdf-tools")
    ]


@W2
def test_discover_with_no_user_datasets_lists_only_bundled(home: Path) -> None:
    from sevn.evals.datasets import discover

    found = discover(bot_id="bot_without_datasets")
    assert found
    assert {ref.source for ref in found} <= {"bundled", "skill"}


@W2
def test_default_skill_roots_include_the_bundled_skills() -> None:
    from sevn.evals.datasets import skill_roots
    from sevn.skills.library import builtin_root

    assert builtin_root() in skill_roots()


@W2
def test_bundled_suites_load_and_are_synthetic() -> None:
    from sevn.evals.datasets import load_dataset

    folder = repo_root() / "host" / "evals" / "agents"
    files = sorted(folder.glob("*.yaml"))
    assert files, "host/evals/agents/ holds the bundled example suite"
    for path in files:
        text = path.read_text(encoding="utf-8")
        for pattern in _PERSONAL:
            assert pattern.search(text) is None, path.name
        loaded = load_dataset(path)
        assert loaded.dataset.cases, path.name
        for case in loaded.dataset.cases:
            assert case.name, path.name
