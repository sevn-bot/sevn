"""Offline release construction with fake Apple utilities."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from support import run

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


@pytest.fixture
def distribution(tmp_path: Path) -> tuple[Path, Path, dict[str, str]]:
    tools = tmp_path / "fake-bin"
    tools.mkdir()
    log = tmp_path / "calls.jsonl"
    fixture = """import json, os, sys
from pathlib import Path
name = Path(sys.argv[0]).name
args = sys.argv[1:]
with Path(os.environ["SPIKE_COMMAND_LOG"]).open("a") as out:
    out.write(json.dumps([name, *args]) + "\\n")
if name == "file":
    print("Mach-O 64-bit executable" if "macho" in Path(args[-1]).name else "text")
elif name == "codesign" and args[0] == "-dv":
    print("Authority=Developer ID Application: Fixture", file=sys.stderr)
elif name == "ditto":
    Path(args[-1]).write_text("fixture archive")
elif name == "xcrun" and args[0] == "notarytool":
    print(json.dumps({"status": os.environ.get("SPIKE_NOTARY_STATUS", "Accepted")}))
elif name == "plutil":
    print(json.loads(Path(args[-1]).read_text())["status"])
"""
    for name in ("file", "codesign", "ditto", "xcrun", "plutil", "spctl"):
        binary = tools / name
        binary.write_text(f"#!{sys.executable}\n{fixture}", encoding="utf-8")
        binary.chmod(0o700)
    env = {
        "PATH": f"{tools}{os.pathsep}{os.defpath}",
        "SPIKE_COMMAND_LOG": str(log),
    }
    app = tmp_path / "With Spaces.app"
    for folder in ("Resources/python/bin", "Resources/site", "MacOS"):
        (app / "Contents" / folder).mkdir(parents=True, exist_ok=True)
    for name in (
        "Resources/python/bin/macho-python",
        "Resources/site/macho-extension.so",
        "Resources/site/note.py",
        "MacOS/sevn-host",
        "MacOS/sevn-helper",
        "MacOS/SevnSpike",
    ):
        (app / "Contents" / name).touch()
    log.touch()
    return app, log, env


def run_script(
    name: str, *args: str | Path, env: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    return run([str(SCRIPTS / name), *(str(arg) for arg in args)], env=env, timeout=30)


def calls(log: Path) -> list[list[str]]:
    return [json.loads(row) for row in log.read_text(encoding="utf-8").splitlines()]


@pytest.mark.parametrize("adhoc", [True, False])
def test_signs_nested_executables_before_sealing_app(distribution, adhoc):
    app, log, env = distribution
    if not adhoc:
        env["SEVN_SIGN_IDENTITY"] = "Developer ID Application: Fixture"
    options = ["--adhoc"] if adhoc else []
    result = run_script("sign.sh", *options, app, env=env)
    assert result.returncode == 0, result.stderr
    signs = [call for call in calls(log) if call[0] == "codesign" and "--sign" in call]
    assert [Path(call[-1]).name for call in signs] == [
        "macho-python",
        "macho-extension.so",
        "sevn-helper",
        "sevn-host",
        app.name,
    ]
    assert all("--options" in call and "runtime" in call for call in signs)
    assert all(("--timestamp=none" if adhoc else "--timestamp") in call for call in signs)
    assert all("--deep" not in call and "--entitlements" not in call for call in signs)
    assert calls(log)[-1][1:4] == ["--verify", "--deep", "--strict"]


def test_prepares_zip_offline_without_notary_credentials(distribution):
    app, log, env = distribution
    output = app.parent / "prepared.zip"
    result = run_script("notarize.sh", "--prepare", app, output, env=env)
    assert result.returncode == 0, result.stderr
    assert output.read_text(encoding="utf-8") == "fixture archive"
    assert [call[0] for call in calls(log)] == ["codesign", "ditto"]


@pytest.mark.parametrize("status", ["Accepted", "Invalid"])
def test_staples_only_after_acceptance(distribution, status):
    app, log, env = distribution
    output = app.parent / "distribution.zip"
    env.update(SEVN_NOTARY_PROFILE="fixture-profile", SPIKE_NOTARY_STATUS=status)
    result = run_script("notarize.sh", "--submit", app, output, env=env)
    commands = calls(log)
    submit = next(call for call in commands if call[:3] == ["xcrun", "notarytool", "submit"])
    assert submit[-5:] == [
        "--keychain-profile",
        "fixture-profile",
        "--wait",
        "--output-format",
        "json",
    ]
    staples = [call[2] for call in commands if call[:2] == ["xcrun", "stapler"]]
    if status == "Accepted":
        assert result.returncode == 0, result.stderr
        assert staples == ["staple", "validate"] and output.exists()
        assert commands[-1][0] == "ditto"
    else:
        assert result.returncode != 0 and not staples and not output.exists()


def test_developer_signing_and_submission_require_explicit_inputs(distribution):
    app, log, env = distribution
    assert run_script("sign.sh", app, env=env).returncode != 0
    assert (
        run_script("notarize.sh", "--submit", app, app.parent / "out.zip", env=env).returncode != 0
    )
    assert calls(log) == []
