"""The reviewer chain in the mergeCraft workflow: who reviews after a run that died."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

_WORKFLOW = Path(__file__).resolve().parents[3] / ".github/workflows/mergecraft.yml"
_JOB = yaml.safe_load(_WORKFLOW.read_text(encoding="utf-8"))["jobs"]["review"]
_STEPS: dict[str, dict[str, Any]] = {step["id"]: step for step in _JOB["steps"] if "id" in step}


def _need(step_id: str, tmp_path: Path, **env: str) -> bool:
    """Run one decision step's own script and read its ``need`` output."""
    output = tmp_path / "output"
    output.unlink(missing_ok=True)
    subprocess.run(  # noqa: S603 - the workflow's own script
        ["/bin/bash", "-c", _STEPS[step_id]["run"]],
        check=True,
        env={"PATH": "/usr/bin:/bin", "GITHUB_OUTPUT": str(output), **env},
    )
    return {"need=true\n": True, "need=false\n": False}[output.read_text(encoding="utf-8")]


@pytest.mark.parametrize(
    ("outcome", "verdict", "need"),
    [
        ("success", "approve", False),
        ("success", "", False),
        ("failure", "", True),
        ("failure", "request_changes", False),
        ("skipped", "", True),
        ("cancelled", "", False),
    ],
)
def test_second_subscription_reviews_only_without_a_verdict(
    tmp_path: Path, outcome: str, verdict: str, need: bool
) -> None:
    assert _need("decide_go", tmp_path, OUTCOME=outcome, VERDICT=verdict) is need


@pytest.mark.parametrize(
    ("first", "second", "need"),
    [
        (("success", "approve"), ("skipped", ""), False),
        (("failure", "request_changes"), ("skipped", ""), False),
        (("failure", ""), ("skipped", ""), True),
        (("failure", ""), ("success", "approve"), False),
        (("failure", ""), ("failure", "request_changes"), False),
        (("failure", ""), ("failure", ""), True),
        (("skipped", ""), ("skipped", ""), True),
        (("skipped", ""), ("success", "approve"), False),
    ],
)
def test_openai_reviews_only_when_no_go_run_reached_a_verdict(
    tmp_path: Path, first: tuple[str, str], second: tuple[str, str], need: bool
) -> None:
    env = dict(
        zip(("OUTCOME", "VERDICT", "BACKUP_OUTCOME", "BACKUP_VERDICT"), first + second, strict=True)
    )
    assert _need("decide", tmp_path, **env) is need


def test_both_subscriptions_run_the_same_review() -> None:
    first, second = _STEPS["review_opencode_go"], _STEPS["review_opencode_go_backup"]
    assert first["uses"] == second["uses"]
    assert first["with"] == second["with"]
    key = "OPENCODE_GO_API_KEY"
    assert first["env"][key] != second["env"][key]
    assert {**first["env"], key: ""} == {**second["env"], key: ""}


def test_a_promotion_review_is_told_to_read_the_whole_diff() -> None:
    prompt = _JOB["env"]["REVIEW_PROMPT"]
    for step in ("review_opencode_go", "review_opencode_go_backup"):
        assert _STEPS[step]["with"]["prompt"] == "${{ env.REVIEW_PROMPT }}"
    # Only a pull request into main gets the instruction; a manual run keeps its own prompt.
    ordinary, rest = prompt.split("github.base_ref == 'main'")
    assert "finish the review with a verdict.{0}'" in ordinary
    assert "WHOLE pull request" not in ordinary
    assert "This run must cover the WHOLE pull request" in rest
    assert "do not approve" in rest
    assert rest.rstrip().endswith("|| github.event.inputs.prompt }}")


def test_the_job_outlasts_every_reviewer() -> None:
    reviews = [_STEPS[name] for name in ("review_opencode_go", "review_opencode_go_backup")]
    minutes = sum(int(step["with"]["timeout"].removesuffix("m")) for step in reviews)
    assert _JOB["timeout-minutes"] > minutes + _STEPS["sdk_review"]["timeout-minutes"]
