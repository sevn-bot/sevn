"""Offline checks for the Dependabot exception to model review."""

import importlib.util
from pathlib import Path

import pytest

GITHUB = Path(__file__).resolve().parents[3] / ".github"
SPEC = importlib.util.spec_from_file_location("review", GITHUB / "scripts/dependabot_review.py")
assert SPEC and SPEC.loader
review = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(review)

HEAD = "a" * 40


@pytest.fixture
def candidate():
    repo = {"full_name": "sevn-bot/sevn"}
    author = {"login": "dependabot[bot]", "id": 49699333, "type": "Bot"}
    pr = {
        "state": "open",
        "draft": False,
        "commits": 1,
        "user": author,
        "base": {"ref": "test", "repo": repo},
        "head": {"ref": "dependabot/uv/test/uv-routine", "repo": repo, "sha": HEAD},
    }
    commit = {
        "sha": HEAD,
        "parents": [{"sha": "b" * 40}],
        "author": author.copy(),
        "committer": {"login": "web-flow", "id": 19864447},
        "commit": {
            "author": {"email": "49699333+dependabot[bot]@users.noreply.github.com"},
            "committer": {"email": "noreply@github.com"},
            "verification": {
                "verified": True,
                "reason": "valid",
                "signature": "-----BEGIN PGP SIGNATURE-----",
                "payload": (
                    "tree " + "c" * 40 + "\nparent " + "b" * 40 + "\nauthor dependabot[bot] "
                    "<49699333+dependabot[bot]@users.noreply.github.com> 0 +0000"
                    + "\ncommitter GitHub <noreply@github.com> 0 +0000\n\nbump"
                ),
            },
        },
    }
    return {"pr": pr, "commit": commit}


def accepts(candidate, reviews=(), *, ancestor=True):
    return review.eligible(
        candidate["pr"], candidate["commit"], list(reviews), HEAD, parent_is_ancestor=ancestor
    )


def test_current_verified_bot_commit_only(candidate):
    assert accepts(candidate)
    assert not accepts(candidate, ancestor=False)


@pytest.mark.parametrize(
    ("path", "replacement"),
    [
        ("pr.draft", True),
        ("pr.state", "closed"),
        ("pr.commits", 2),
        ("pr.user.id", 42),
        ("pr.user.login", "human"),
        ("pr.user.type", "User"),
        ("pr.head.sha", "f" * 40),
        ("pr.head.repo.full_name", "fork/sevn"),
        ("pr.head.ref", "topic"),
        ("pr.base.ref", "main"),
        ("commit.sha", "f" * 40),
        ("commit.author.id", 42),
        ("commit.committer.id", 42),
        ("commit.parents", [{"sha": "b" * 40}, {"sha": "c" * 40}]),
        ("commit.commit.author.email", "other@example.invalid"),
        ("commit.commit.verification.verified", False),
        ("commit.commit.verification.reason", "unsigned"),
        ("commit.commit.verification.signature", None),
        ("commit.commit.verification.payload", "untrusted"),
    ],
)
def test_rejects_untrusted_or_stale_update(candidate, path, replacement):
    *prefix, field = path.split(".")
    obj = candidate
    for part in prefix:
        obj = obj[part]
    obj[field] = replacement
    assert not accepts(candidate)


def test_honor_each_reviewers_latest_decision(candidate):
    block = {"user": {"id": 1, "login": "owner"}, "state": "CHANGES_REQUESTED", "commit_id": HEAD}
    other = {"user": {"id": 2, "login": "other"}, "state": "APPROVED", "commit_id": HEAD}
    assert not accepts(candidate, [block, other, dict(block, state="COMMENTED")])
    assert accepts(candidate, [block, dict(block, state="APPROVED")])


def test_bot_job_uses_read_only_base_code_and_keeps_the_required_gate():
    import yaml

    jobs = yaml.safe_load((GITHUB / "workflows/mergecraft.yml").read_text())["jobs"]
    bot = jobs["dependabot"]
    assert bot["permissions"] == {"contents": "read", "pull-requests": "read"}
    assert "secrets." not in str(bot)
    assert "github.event.pull_request.user.login == 'dependabot[bot]'" in bot["if"]
    assert "github.event.pull_request.user.login != 'dependabot[bot]'" in jobs["review"]["if"]
    checkout = bot["steps"][0]["with"]
    assert checkout["ref"] == "${{ github.event.pull_request.base.sha }}"
    assert checkout["persist-credentials"] is False
    gate = jobs["mergecraft"]
    assert gate["name"] == "mergecraft review"
    assert set(gate["needs"]) == {"review", "dependabot"}
    assert "always()" in gate["if"]
    assert "needs.dependabot.result" in gate["steps"][-1]["env"]["RESULT"]
    assert "needs.review.result" in gate["steps"][-1]["env"]["RESULT"]
