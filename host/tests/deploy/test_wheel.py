"""Release wheel, ``make wheel``, the release workflow and the Linux CI jobs (plan 0025 D3, D12).

Workflows and the Makefile are parsed (``make -n``), never run. The wheel test builds
from the working tree with ``uv build`` offline and needs the SPA in
``host/src/sevn/_web`` (``make build-web``); it skips when either is unavailable.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
import zipfile
from pathlib import Path
from typing import Any

import pytest
from support.repo import repo_root

_ROOT = repo_root()
_SPEC = importlib.util.spec_from_file_location("ci_gate", _ROOT / ".github/scripts/ci_gate.py")
assert _SPEC and _SPEC.loader
ci_gate = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(ci_gate)


def _yaml(path: Path) -> dict[str, Any]:
    yaml = pytest.importorskip("yaml")
    loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(loaded, dict)
    return loaded


def _on(workflow: dict[str, Any]) -> dict[str, Any]:
    # PyYAML reads the bare key `on` as the boolean True.
    trigger = workflow.get("on", workflow.get(True))
    assert isinstance(trigger, dict), trigger
    return trigger


def _steps_text(job: dict[str, Any]) -> str:
    parts: list[str] = []
    for step in job.get("steps", []):
        parts.append(str(step.get("uses", "")))
        parts.append(str(step.get("run", "")))
        parts.append(str(step.get("with", "")))
    return "\n".join(parts)


def _make_dry_run(target: str, *extra: str) -> str:
    completed = subprocess.run(  # noqa: S603 — make -n on a fixed Makefile target, no shell
        ["make", "-n", target, *extra],  # noqa: S607 — the repo Makefile target CI runs
        cwd=_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    return completed.stdout


# --- wheel (D3) --------------------------------------------------------------


def test_make_wheel_builds_the_spa_then_the_wheel_and_sums() -> None:
    plan = _make_dry_run("wheel")
    web_at = min(
        (plan.find(token) for token in ("pnpm", "build-web", "vite build") if token in plan),
        default=-1,
    )
    build_at = plan.find("uv build")
    assert web_at >= 0, plan
    assert build_at > web_at, plan
    assert "_web" in plan
    assert "SHA256SUMS" in plan


def test_built_wheel_contains_the_web_app(tmp_path: Path) -> None:
    index = _ROOT / "host" / "src" / "sevn" / "_web" / "index.html"
    if not index.is_file():
        pytest.skip("host/src/sevn/_web is not built (make build-web)")
    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("uv is not installed")
    completed = subprocess.run(  # noqa: S603 — uv from PATH builds this repo's wheel
        [uv, "build", "--package", "sevn", "--wheel", "--out-dir", str(tmp_path)],
        cwd=_ROOT,
        env={**os.environ, "UV_OFFLINE": "1"},
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    if completed.returncode != 0:
        pytest.skip(f"offline wheel build unavailable: {completed.stderr.strip()[-200:]}")
    wheels = list(tmp_path.glob("sevn-*-py3-none-any.whl"))
    assert len(wheels) == 1, wheels
    with zipfile.ZipFile(wheels[0]) as archive:
        names = set(archive.namelist())
    assert "sevn/_web/index.html" in names
    assert (
        "sevn/runtime/manifest.toml" in names
        or not (_ROOT / "host" / "src" / "sevn" / "runtime" / "manifest.toml").is_file()
    )


def test_release_workflow_publishes_wheel_and_sums_on_tags() -> None:
    path = _ROOT / ".github" / "workflows" / "release.yml"
    workflow = _yaml(path)
    tags = _on(workflow)["push"]["tags"]
    assert "v*" in tags
    text = path.read_text(encoding="utf-8")
    assert "pnpm" in text
    assert "_web" in text
    assert "uv build" in text
    assert "SHA256SUMS" in text
    assert re.search(r"contents:\s*write", text)
    jobs = workflow["jobs"]
    assert any(".whl" in _steps_text(job) for job in jobs.values())
    assert "${{ secrets.GITHUB_TOKEN }}" in text or "github.token" in text
    other_secrets = re.findall(r"\$\{\{\s*secrets\.(\w+)", text)
    assert set(other_secrets) <= {"GITHUB_TOKEN"}, other_secrets
    # A release build never restores a cache another workflow could have written.
    for job in jobs.values():
        for step in job.get("steps", []):
            if str(step.get("uses", "")).startswith("astral-sh/setup-uv@"):
                assert step.get("with", {}).get("enable-cache") is False, step
            if str(step.get("uses", "")).startswith("actions/setup-node@"):
                assert step.get("with", {}).get("package-manager-cache") is False, step


def test_release_workflows_disable_dependency_caches() -> None:
    paths = sorted((_ROOT / ".github" / "workflows").glob("release*.yml"))
    assert paths
    for path in paths:
        workflow = _yaml(path)
        for job in workflow["jobs"].values():
            for step in job.get("steps", []):
                uses = str(step.get("uses", ""))
                inputs = step.get("with", {})
                if uses.startswith("astral-sh/setup-uv@"):
                    assert inputs.get("enable-cache") is False, (path.name, step)
                if uses.startswith("actions/setup-node@"):
                    assert inputs.get("package-manager-cache") is False, (path.name, step)
                    assert "cache" not in inputs, (path.name, step)


# --- CI jobs (D12) -----------------------------------------------------------


def _ci() -> dict[str, Any]:
    return _yaml(_ROOT / ".github" / "workflows" / "ci.yml")


def test_ci_runs_on_push_and_pull_request_to_main_and_test() -> None:
    assert _on(_ci()) == {
        "push": {"branches": ["main", "test"]},
        "pull_request": {"branches": ["main", "test"]},
    }


def test_ci_policy_files_run_the_full_matrix() -> None:
    yaml = pytest.importorskip("yaml")
    steps = _ci()["jobs"]["changes"]["steps"]
    filters = yaml.safe_load(steps[1]["with"]["filters"])
    for name in ("ci", "host"):
        assert {".github/scripts/**", ".github/workflows/**", ".github/dependabot.yml"} <= set(
            filters[name]
        )


def test_ci_runs_every_shared_job_on_pushes_and_filters_pull_requests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    jobs = _ci()["jobs"]
    gate = jobs["gate"]
    assert gate["name"] == "CI gate"
    assert gate["if"] == "always()"
    all_jobs = set(jobs) - {"gate"}
    assert set(gate["needs"]) == all_jobs
    baseline = {"changes", "lint-typecheck"}
    for job in all_jobs - baseline:
        assert jobs[job]["if"] == f"contains(fromJSON(needs.changes.outputs.required), '{job}')"

    def plan(event: str, branch: str, *changes: str) -> set[str]:
        output = tmp_path / "output"
        output.write_text("", encoding="utf-8")
        monkeypatch.setenv("GITHUB_EVENT_NAME", event)
        monkeypatch.setenv("GITHUB_REF_NAME", branch if event == "push" else "42/merge")
        monkeypatch.setenv("GITHUB_BASE_REF", branch if event == "pull_request" else "")
        monkeypatch.setenv("GITHUB_OUTPUT", str(output))
        monkeypatch.setenv("CHANGED", json.dumps(changes))
        assert jobs["changes"]["steps"][-1]["run"] == "python3 -I .github/scripts/ci_gate.py plan"
        ci_gate.main("plan")
        return set(json.loads(output.read_text().removeprefix("required=")))

    assert plan("pull_request", "test", "dockerfiles") == baseline | {"images"}
    assert plan("pull_request", "test", "linux-deps") == baseline | {"linux-app", "linux-app-smoke"}
    assert plan("pull_request", "test", "swift-deps") == baseline | {
        job for job in jobs if job.startswith("apple-")
    }
    assert plan("push", "main") == all_jobs
    assert plan("push", "test") == all_jobs - {"install-sh", "linux-app", "linux-app-smoke"}
    assert plan("pull_request", "test", "ci") == all_jobs
    assert plan("pull_request", "test", "host", "web") == baseline | {"test-host", "test-web"}
    assert plan("pull_request", "main", "edge") == baseline | {"install-sh", "test-edge", "e2e"}
    assert plan("pull_request", "main", "apple") == baseline | {"install-sh"} | {
        job for job in jobs if job.startswith("apple-")
    }


def test_gate_rejects_skipped_required_jobs_and_any_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    step = _ci()["jobs"]["gate"]["steps"][-1]
    assert step["run"] == "python3 -I .github/scripts/ci_gate.py check"
    jobs = {
        "changes": {
            "result": "success",
            "outputs": {"required": '["changes","lint-typecheck","test-host"]'},
        },
        "lint-typecheck": {"result": "success"},
        "test-host": {"result": "success"},
        "test-edge": {"result": "skipped"},
    }
    monkeypatch.setenv("RESULTS", json.dumps(jobs))
    ci_gate.main("check")
    for job, result in (
        ("test-edge", "failure"),
        ("test-host", "skipped"),
        ("changes", "cancelled"),
    ):
        failed = {**jobs, job: {**jobs[job], "result": result}}
        with pytest.raises(ValueError, match=f"{job}: {result}"):
            ci_gate.check_results(failed)
    del jobs["test-host"]
    with pytest.raises(ValueError, match="test-host: missing"):
        ci_gate.check_results(jobs)
    jobs["changes"]["outputs"] = {"required": "[]"}
    with pytest.raises(ValueError, match="Incomplete CI plan"):
        ci_gate.check_results(jobs)
    with pytest.raises(KeyError):
        ci_gate.check_results({})


def test_release_trust_boundaries() -> None:
    workflows = _ROOT / ".github" / "workflows"
    jobs = _yaml(workflows / "release.yml")["jobs"]
    assert jobs["wheel"]["permissions"]["contents"] == "read"
    assert "git merge-base --is-ancestor HEAD origin/main" in _steps_text(jobs["wheel"])
    assert "branch=main&event=push&head_sha=" in _steps_text(jobs["wheel"])
    assert jobs["publish"]["needs"] == "wheel"
    assert jobs["publish"]["environment"] == "release"
    assert "--clobber" not in _steps_text(jobs["publish"])
    macos = _yaml(workflows / "release-macos.yml")["jobs"]["release-macos"]
    assert macos["environment"] == "macos-signing"
    assert macos["if"] == "github.ref == 'refs/heads/main'"


def test_edge_job_installs_python_for_the_selfhost_tests() -> None:
    assert "uv sync" in _steps_text(_ci()["jobs"]["test-edge"])


def test_ci_split_jobs_replace_monolithic_make_ci() -> None:
    jobs = _ci()["jobs"]
    assert "ci" not in jobs
    assert "make ci-fast" in _steps_text(jobs["lint-typecheck"])
    assert "make test-host" in _steps_text(jobs["test-host"])
    assert jobs["changes"]["steps"][1]["uses"].startswith("dorny/paths-filter@")


def test_host_arch_job_runs_host_tests_in_archlinux() -> None:
    job = _ci()["jobs"]["host-arch"]
    container = job["container"]
    image = container if isinstance(container, str) else container["image"]
    assert image.startswith("archlinux:base")
    text = _steps_text(job)
    assert "pacman" in text
    assert "bubblewrap" in text
    assert "make test-host" in text


def test_install_sh_job_runs_shellcheck_and_both_distros() -> None:
    job = _ci()["jobs"]["install-sh"]
    text = _steps_text(job) + str(job.get("strategy", ""))
    assert "shellcheck" in text
    assert "install.sh" in text
    assert "--no-service" in text
    assert "--wheel" in text
    assert "ubuntu:24.04" in text
    assert "archlinux:base" in text
    assert "doctor --json" in text


def test_images_job_builds_both_images_and_checks_runtimes() -> None:
    job = _ci()["jobs"]["images"]
    text = _steps_text(job) + str(job.get("strategy", ""))
    assert "Dockerfile.ubuntu" in text
    assert "deploy/Dockerfile" in text
    assert "/health" in text
    assert "runtimes list" in text


def test_new_ci_jobs_use_no_secrets() -> None:
    jobs = _ci()["jobs"]
    for name in ("host-arch", "install-sh", "images", "lint-typecheck", "test-host"):
        assert "${{ secrets" not in str(jobs[name]), name


def test_make_build_apple_forwards_release_version_settings() -> None:
    plan = _make_dry_run(
        "build-apple",
        "APPLE_MARKETING_VERSION=1.2.3",
        "APPLE_BUILD_NUMBER=456",
    )
    assert 'MARKETING_VERSION="1.2.3"' in plan
    assert 'CURRENT_PROJECT_VERSION="456"' in plan
