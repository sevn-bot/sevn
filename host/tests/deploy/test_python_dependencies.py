"""Regression checks for the Pydantic AI release family in the host workspace."""

import tomllib
from fnmatch import fnmatchcase

import yaml
from support.repo import repo_root

ROOT = repo_root()
AI_PACKAGES = ("pydantic-ai-slim", "pydantic-evals", "pydantic-graph")


def test_evals_uses_the_slim_extra_without_an_independent_release_pin():
    lock = tomllib.loads((ROOT / "uv.lock").read_text())
    packages = {package["name"]: package for package in lock["package"]}
    direct = {dep["name"]: dep for dep in packages["sevn"]["dependencies"]}

    assert "evals" in direct["pydantic-ai-slim"]["extra"]
    assert "pydantic-evals" not in direct
    assert len({packages[name]["version"] for name in AI_PACKAGES}) == 1


def test_dependabot_matches_ai_packages_before_the_generic_uv_group():
    config = yaml.safe_load((ROOT / ".github/dependabot.yml").read_text())
    groups = next(
        entry["groups"]
        for entry in config["updates"]
        if entry["package-ecosystem"] == "uv" and "/" in entry["directories"]
    )
    for package in AI_PACKAGES:
        # Dependabot assigns each dependency to the first matching group.
        first = next(
            group
            for group in groups.values()
            if any(fnmatchcase(package, pattern) for pattern in group["patterns"])
        )
        assert set(first["patterns"]) == set(AI_PACKAGES)
