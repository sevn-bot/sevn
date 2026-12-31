"""Plan CI once and reject skipped, failed or missing required jobs."""

import json
import os
import sys
from typing import Any

BASELINE = {"changes", "lint-typecheck"}
COMPONENTS = {"host", "web", "link", "edge"}


def required_jobs(event: str, branch: str, changed: set[str]) -> set[str]:
    if event not in {"push", "pull_request"} or branch not in {"main", "test"}:
        raise ValueError(f"Unexpected CI event or branch: {event} {branch}")
    push = event == "push"
    main = branch == "main"
    full = "ci" in changed
    shared = push or full
    jobs = BASELINE.copy()
    for component in COMPONENTS:
        if shared or component in changed:
            jobs.add("test-" + component)
    if shared or (main and changed & COMPONENTS):
        jobs.add("e2e")
    if shared or (main and changed & {"host", "web"}):
        jobs.add("build-web")
    if shared or (main and "host" in changed):
        jobs.add("host-arch")
    if shared or "dockerfiles" in changed or (main and "deploy" in changed):
        jobs.add("images")
    if shared or "swift-deps" in changed or (main and "apple" in changed):
        jobs.update(
            {
                "apple-xcframework",
                "apple-test-macos",
                "apple-test-link-ios",
                "apple-build-macos",
                "apple-build-ios",
            }
        )
    if full or main:
        jobs.add("install-sh")
    if full or "linux-deps" in changed or (main and (push or "linux-app" in changed)):
        jobs.update({"linux-app", "linux-app-smoke"})
    return jobs


def check_results(jobs: dict[str, Any]) -> None:
    required = set(json.loads(jobs["changes"]["outputs"]["required"]))
    if not BASELINE <= required:
        raise ValueError("Incomplete CI plan")
    for name in sorted(required | jobs.keys()):
        result = jobs.get(name, {}).get("result", "missing")
        if result == "success" or (result == "skipped" and name not in required):
            continue
        raise ValueError(f"{name}: {result}")


def main(command: str) -> None:
    if command == "plan":
        event = os.environ["GITHUB_EVENT_NAME"]
        branch = os.environ["GITHUB_REF_NAME" if event == "push" else "GITHUB_BASE_REF"]
        changed = set() if event == "push" else set(json.loads(os.environ["CHANGED"]))
        required = sorted(required_jobs(event, branch, changed))
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
            print("required=" + json.dumps(required), file=out)
    elif command == "check":
        check_results(json.loads(os.environ["RESULTS"]))
    else:
        raise ValueError(f"Unknown command: {command}")


if __name__ == "__main__":
    main(sys.argv[1])
