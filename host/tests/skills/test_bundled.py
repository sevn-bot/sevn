"""The production bundled set satisfies D7 and has no legacy imports."""

import re
from pathlib import Path

import pytest
from support.repo import repo_root

pytestmark = pytest.mark.xfail(reason="green after W5", strict=False)

REQUIRED = {
    "pdf",
    "defuddle",
    "yt-dlp",
    "google-workspace",
    "email-management",
    "obsidian-markdown",
    "scheduling",
    "kokoro-tts",
}
OPTIONAL = {
    "proton-management",
    "obsidian-bases",
    "obsidian-cli",
    "json-canvas",
    "media-generation",
    "discogs-collection",
    "discogs-database",
    "discogs-identity",
    "discogs-marketplace",
    "discogs-shared",
    "discogs-wantlist",
    "social-media-manager",
    "reddit-karma-loop",
    "job-ops",
    "last30days",
    "buzz",
    "printing-press-library",
}


def _directories() -> list[Path]:
    return sorted(item.parent for item in (repo_root() / "skills").glob("*/SKILL.md"))


def test_bundled_skills_all_valid() -> None:
    from sevn.skills.spec import read_skill

    folders = _directories()
    present = {folder.name for folder in folders}
    assert REQUIRED <= present
    plan = repo_root() / ".ignorelocal/waves/0030-runtimes-skills-bots-wave-plan.md"
    if plan.exists():
        wave = plan.read_text().split("## Wave W5 ", 1)[1].split("## Wave W6 ", 1)[0]
        for missing in OPTIONAL - present:
            assert re.search(rf"(?im)^[-*|].*defer.*\b{re.escape(missing)}\b", wave)
    for folder in folders:
        result = read_skill(folder)
        assert not result.problem, (folder.name, result.problem)


def test_bundled_scripts_do_not_import_legacy() -> None:
    folders = _directories()
    assert REQUIRED <= {folder.name for folder in folders}
    illegal = re.compile(r"(?m)^(?:from|import) sevn\.(?!skills(?:\.|\s|$))")
    for folder in folders:
        for path in (folder / "scripts").rglob("*.py"):
            assert not illegal.search(path.read_text()), path
