"""macOS release version propagation and appcast ordering (plan 0070 D11)."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import plistlib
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


def _run(*args: str) -> tuple[int, str, str]:
    spec = importlib.util.spec_from_file_location("verify_release_version", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    stdout = io.StringIO()
    stderr = io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        code = module.main(list(args))
    return code, stdout.getvalue(), stderr.getvalue()


def test_release_workflow_supplies_monotonic_versions_and_checks_appcast() -> None:
    workflow = _WORKFLOW.read_text(encoding="utf-8")
    assert 'APPLE_MARKETING_VERSION: "0.1.${{ github.run_number }}"' in workflow
    assert 'APPLE_BUILD_NUMBER: "${{ github.run_number }}"' in workflow
    assert 'APPLE_MARKETING_VERSION="$APPLE_MARKETING_VERSION"' in workflow
    assert 'APPLE_BUILD_NUMBER="$APPLE_BUILD_NUMBER"' in workflow
    assert "verify_release_version.py" in workflow
    assert "--appcast" in workflow
    assert '--write-out "%{http_code}"' in workflow
    assert "404)" in workflow


def test_verify_release_version_requires_version_and_build_advance(tmp_path: Path) -> None:
    app = _app(tmp_path, "0.1.9", "9")
    older = _appcast(tmp_path, "0.1.8", "8")
    ok_code, ok_out, ok_err = _run(
        str(app),
        "--appcast",
        str(older),
        "--expected-version",
        "0.1.9",
        "--expected-build",
        "9",
    )
    assert ok_code == 0, ok_err
    assert "release version ok: 0.1.9 (9)" in ok_out

    same_version_code, _, same_version_err = _run(
        str(app), "--appcast", str(_appcast(tmp_path, "0.1.9", "8"))
    )
    assert same_version_code == 1
    assert "does not advance appcast version" in same_version_err

    same_build_code, _, same_build_err = _run(
        str(app), "--appcast", str(_appcast(tmp_path, "0.1.8", "9"))
    )
    assert same_build_code == 1
    assert "does not advance appcast build" in same_build_err

    wrong_code, _, wrong_err = _run(
        str(app), "--expected-version", "0.1.10", "--expected-build", "10"
    )
    assert wrong_code == 1
    assert "expected" in wrong_err


def test_bundle_host_installs_frozen_hashed_requirements() -> None:
    script = (_ROOT / "apps" / "apple" / "scripts" / "bundle_host.sh").read_text(encoding="utf-8")
    assert "uv export --frozen --no-dev --no-emit-workspace" in script
    assert "--require-hashes" in script
    assert '--no-deps "$WHEEL"' in script
    bundle_test = (_ROOT / "apps" / "apple" / "scripts" / "tests" / "test_bundle.sh").read_text(
        encoding="utf-8"
    )
    assert "bundled packages not pinned by uv.lock" in bundle_test
