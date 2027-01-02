"""Offline checks for the GitHub ruleset bootstrap and review gates."""

import importlib.util
from pathlib import Path

import yaml

GITHUB = Path(__file__).resolve().parents[3] / ".github"
SPEC = importlib.util.spec_from_file_location("policy", GITHUB / "scripts/repository_policy.py")
assert SPEC and SPEC.loader
policy = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(policy)


def test_checks_have_matching_workflow_jobs():
    names = {
        job.get("name", key)
        for path in (GITHUB / "workflows").glob("*.yml")
        for key, job in yaml.safe_load(path.read_text())["jobs"].items()
    }
    for branch in policy.rulesets(True)[:2]:
        params = branch["rules"][-1]["parameters"]
        assert params["strict_required_status_checks_policy"] == (branch["name"] == "protect-main")
        for check in params["required_status_checks"]:
            assert check["context"] in names
            assert check["integration_id"] == 15368


def _checks(ruleset):
    return {c["context"] for c in ruleset["rules"][-1]["parameters"]["required_status_checks"]}


def test_only_test_requires_the_review():
    test, main = policy.rulesets(True)[:2]
    assert policy.REVIEW_CHECK in _checks(test)
    assert policy.REVIEW_CHECK not in _checks(main)
    assert {"CI gate", "Secret scan", "Dependency review", "Promotion source"} <= _checks(main)


def test_a_main_ruleset_that_required_the_review_is_migrated(monkeypatch):
    live = dict(policy.with_review(policy.rulesets(False)[1]), id=2)
    state = {"/rulesets/2": live}
    writes = []

    def api(path, method="GET", data=None):
        if path.startswith("/git/trees/"):
            return {"tree": []}
        if path.startswith("/rulesets?"):
            return [*state.values(), *others]
        if method == "PUT":
            writes.append(path)
            state[path] = dict(data, id=2)
        return state.get(path) or next(o for o in others if f"/rulesets/{o['id']}" == path)

    others = [
        dict(p, id=n)
        for n, p in enumerate(policy.rulesets(False), start=10)
        if p["name"] != "protect-main"
    ]
    monkeypatch.setattr(policy, "api", api)
    assert not policy.check_rules(False)
    assert not writes
    assert policy.check_rules(True)
    assert writes == ["/rulesets/2"]
    assert policy.REVIEW_CHECK not in _checks(state["/rulesets/2"])
    assert policy.check_rules(False)


def test_policy_is_idempotent_and_preserves_custom_rules(monkeypatch):
    state = {}
    files = []
    writes = []

    def api(path, method="GET", data=None):
        if path.startswith("/git/trees/"):
            return {"tree": files}
        if path.startswith("/rulesets?"):
            return list(state.values())
        if method != "GET":
            writes.append(method)
            number = len(state) + 1 if method == "POST" else int(path.split("/")[-1])
            path = f"/rulesets/{number}"
            state[path] = dict(data, id=number)
        return state[path]

    monkeypatch.setattr(policy, "api", api)
    assert not policy.check_rules(False)
    assert not writes
    assert policy.check_rules(True)
    assert policy.check_rules(True)
    assert writes == ["POST"] * 4
    main = state["/rulesets/2"]
    files.append({"path": ".github/workflows/merge-source.yml"})
    assert not policy.check_rules(False)
    main["bypass_actors"] = [{"actor_type": "Team", "actor_id": 123}]
    assert not policy.check_rules(True)
    assert "PUT" not in writes
    del main["bypass_actors"]
    assert policy.check_rules(True)
    assert policy.check_rules(False)
    assert writes.count("PUT") == 1
    assert policy.matches(state["/rulesets/2"], policy.rulesets(True)[1])


def test_release_jobs_check_for_environment_protection_before_use():
    for filename, job, name in (
        ("release.yml", "wheel", "release"),
        ("release-macos.yml", "release-macos", "macos-signing"),
    ):
        workflow = yaml.safe_load((GITHUB / "workflows" / filename).read_text())
        first = workflow["jobs"][job]["steps"][0]["run"]
        assert f"/environments/{name}" in first
        assert "required_reviewers" in first
        assert "custom_branch_policies" in first
        assert "jq -e" in first
