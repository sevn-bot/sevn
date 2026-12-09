"""Specs and optimistic, immutable skill revisions."""

from pathlib import Path

import pytest
from support.chat import connected

pytestmark = pytest.mark.xfail(reason="green after W5", strict=False)


@pytest.mark.parametrize(
    ("folder", "name", "description"),
    [
        ("bad_name", "bad_name", "ok"),
        ("scope", "other", "ok"),
        ("scope", "scope", ""),
        ("scope", "scope", "x" * 1025),
    ],
)
def test_spec_validation(tmp_path: Path, folder: str, name: str, description: str) -> None:
    from sevn.skills.spec import read_skill

    root = tmp_path / folder
    root.mkdir()
    (root / "SKILL.md").write_text(
        f'---\nname: "{name}"\ndescription: "{description}"\n---\n# Fixture\n'
    )
    result = read_skill(root)
    assert result.problem
    assert "name" in result.problem.lower() or "description" in result.problem.lower()


async def test_revisions_immutable_and_expected_revision_checked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sevn.domain.errors import DomainError
    from sevn.skills.library import SkillLibrary

    async with connected(tmp_path, monkeypatch):
        library = SkillLibrary(root=tmp_path / "Skills")
        original = await library.create("fixture", "Read a fixture", "first")
        revision = await library.revise(
            "fixture", expected_revision=original.revision, body="second"
        )
        assert original.revision != revision.revision
        assert "first" in (original.path / "SKILL.md").read_text()
        assert "second" in (revision.path / "SKILL.md").read_text()
        assert original.sha256 != revision.sha256
        with pytest.raises(DomainError, match="revision") as caught:
            await library.revise("fixture", expected_revision=original.revision, body="stale")
        assert caught.value.code == "revision_conflict"
        assert "second" in (revision.path / "SKILL.md").read_text()
