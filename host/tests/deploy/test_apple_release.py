"""macOS release version propagation and appcast ordering (plan 0070 D11)."""

from __future__ import annotations

import plistlib
import subprocess
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[3]
_SCRIPT = _ROOT / "apps" / "apple" / "scripts" / "verify_release_version.py"
_WORKFLOW = _ROOT / ".github" / "workflows" / "release-macos.yml"


def _app(tmp_path: Path, version: str, build: str) -> Path:
    app = tmp_path / "Sevn.app"
    contents = app / "Contents"
    contents.mkdir(parents=True, exist_ok=True)
    with (contents / "Info.plist").open("wb") as handle:
        plistlib.dump(
            {
                "CFBundleShortVersionString": version,
                "CFBundleVersion": build,
                "SUFeedURL": "https://sevn.bot/appcast/macos.xml",
            },
            handle,
        )
    return app


def _appcast(tmp_path: Path, version: str, build: str) -> Path:
    path = tmp_path / "appcast.xml"
    path.write_text(
        f"""<?xml version="1.0" encoding="utf-8"?>
<rss version="2.0" xmlns:sparkle="http://www.andymatuschak.org/xml-namespaces/sparkle">
  <channel><item>
    <title>Version {version}</title>
    <sparkle:shortVersionString>{version}</sparkle:shortVersionString>
    <sparkle:version>{build}</sparkle:version>
    <enclosure url="https://sevn.bot/releases/Sevn.dmg" sparkle:version="{build}"
      sparkle:shortVersionString="{version}" />
  </item></channel>
</rss>
""",
        encoding="utf-8",
    )
    return path


def _run(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 — fixed script args under test
        [sys.executable, str(_SCRIPT), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def test_release_workflow_supplies_monotonic_versions_and_checks_appcast() -> None:
    workflow = _WORKFLOW.read_text(encoding="utf-8")
    assert 'APPLE_MARKETING_VERSION: "0.1.${{ github.run_number }}"' in workflow
    assert 'APPLE_BUILD_NUMBER: "${{ github.run_number }}"' in workflow
    assert 'APPLE_MARKETING_VERSION="$APPLE_MARKETING_VERSION"' in workflow
    assert 'APPLE_BUILD_NUMBER="$APPLE_BUILD_NUMBER"' in workflow
    assert "verify_release_version.py" in workflow
    assert "--appcast" in workflow


def test_make_build_apple_forwards_version_settings() -> None:
    completed = subprocess.run(
        [  # noqa: S607 — repo Makefile target CI runs
            "make",
            "-n",
            "build-apple",
            "APPLE_MARKETING_VERSION=1.2.3",
            "APPLE_BUILD_NUMBER=456",
        ],
        cwd=_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert 'MARKETING_VERSION="1.2.3"' in completed.stdout
    assert 'CURRENT_PROJECT_VERSION="456"' in completed.stdout


def test_verify_release_version_requires_version_and_build_advance(tmp_path: Path) -> None:
    app = _app(tmp_path, "0.1.9", "9")
    older = _appcast(tmp_path, "0.1.8", "8")
    ok = _run(
        str(app),
        "--appcast",
        str(older),
        "--expected-version",
        "0.1.9",
        "--expected-build",
        "9",
    )
    assert ok.returncode == 0, ok.stderr
    assert "release version ok: 0.1.9 (9)" in ok.stdout

    same_version = _run(str(app), "--appcast", str(_appcast(tmp_path, "0.1.9", "8")))
    assert same_version.returncode == 1
    assert "does not advance appcast version" in same_version.stderr

    same_build = _run(str(app), "--appcast", str(_appcast(tmp_path, "0.1.8", "9")))
    assert same_build.returncode == 1
    assert "does not advance appcast build" in same_build.stderr

    wrong = _run(str(app), "--expected-version", "0.1.10", "--expected-build", "10")
    assert wrong.returncode == 1
    assert "expected" in wrong.stderr
