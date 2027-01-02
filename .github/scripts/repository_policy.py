"""Audit Sevn repository rules, or provision missing rules with GH_TOKEN."""

import argparse
import json
import os
from http.client import HTTPSConnection
from typing import Any
from urllib.parse import urlsplit
from urllib.request import getproxies, proxy_bypass

REPO = "sevn-bot/sevn"
REVIEWER_ID = 1254687  # alexhawat
CHECKS = ["CI gate", "Secret scan", "Dependency review"]
# Pull requests into test are reviewed. A promotion into main is not: it is the sum of
# those pull requests and too large for one review to read.
REVIEW_CHECK = "mergecraft review"


def api(path: str, method: str = "GET", data: Any = None) -> Any:
    token = os.environ.get("GH_TOKEN")
    if not token:
        raise SystemExit("Set GH_TOKEN using your GitHub CLI login")
    host = "api.github.com"
    proxy = urlsplit(getproxies().get("https", ""))
    if proxy.scheme == "http" and proxy.hostname and not proxy_bypass(host):
        connection = HTTPSConnection(proxy.hostname, proxy.port or 80, timeout=30)
        connection.set_tunnel(host, 443)
    else:
        connection = HTTPSConnection(host, timeout=30)
    try:
        connection.request(
            method,
            f"/repos/{REPO}{path}",
            body=json.dumps(data) if data is not None else None,
            headers={
                "Authorization": f"Bearer {token}",
                "User-Agent": "sevn-repository-policy",
                "Content-Type": "application/json",
                "Accept": "application/vnd.github+json",
            },
        )
        response = connection.getresponse()
        body = response.read()
        if not 200 <= response.status < 300:
            raise SystemExit(f"{method} {path} failed with HTTP {response.status}")
        return json.loads(body) if body else None
    finally:
        connection.close()


def rulesets(main_ready: bool) -> list[dict[str, Any]]:
    policies = []
    for branch in ("test", "main"):
        main = branch == "main"
        checks = CHECKS.copy()
        if not main:
            checks.append(REVIEW_CHECK)
        if main:
            checks.append("Promotion source")
            if main_ready:
                checks.append("Merge source (test only)")
        policies.append(
            {
                "name": f"protect-{branch}",
                "target": "branch",
                "enforcement": "active",
                "conditions": {"ref_name": {"include": [f"refs/heads/{branch}"], "exclude": []}},
                "rules": [
                    {"type": "deletion"},
                    {"type": "non_fast_forward"},
                    {
                        "type": "pull_request",
                        "parameters": {
                            "allowed_merge_methods": ["merge"],
                            "required_approving_review_count": 0,
                            "dismiss_stale_reviews_on_push": main,
                            "require_code_owner_review": False,
                            "require_last_push_approval": False,
                            "required_review_thread_resolution": main,
                        },
                    },
                    {
                        "type": "required_status_checks",
                        "parameters": {
                            "strict_required_status_checks_policy": main,
                            "do_not_enforce_on_create": False,
                            "required_status_checks": [
                                {"context": name, "integration_id": 15368} for name in checks
                            ],
                        },
                    },
                ],
            }
        )
    for name, restrictions in (
        ("protect-version-tags", ["deletion", "update"]),
        ("release-managers", ["creation"]),
    ):
        policy: dict[str, Any] = {
            "name": name,
            "target": "tag",
            "enforcement": "active",
            "conditions": {"ref_name": {"include": ["refs/tags/v*"], "exclude": []}},
            "rules": [{"type": kind} for kind in restrictions],
        }
        if name == "release-managers":
            policy["bypass_actors"] = [
                {"actor_type": "RepositoryRole", "actor_id": 5, "bypass_mode": "always"}
            ]
        policies.append(policy)
    return policies


def with_review(policy: dict[str, Any]) -> dict[str, Any]:
    """`policy` as it was when it also required the review check."""
    earlier = json.loads(json.dumps(policy))
    earlier["rules"][-1]["parameters"]["required_status_checks"].append(
        {"context": REVIEW_CHECK, "integration_id": 15368}
    )
    return earlier


def matches(actual: Any, expected: Any) -> bool:
    # GitHub adds server-managed fields and can reorder rules and checks.
    if isinstance(expected, dict):
        return isinstance(actual, dict) and all(
            matches(actual.get(k), v) for k, v in expected.items()
        )
    if isinstance(expected, list):
        return (
            isinstance(actual, list)
            and len(actual) == len(expected)
            and all(any(matches(item, v) for item in actual) for v in expected)
        )
    return actual == expected


def check_rules(apply: bool) -> bool:
    current = {row["name"]: row for row in api("/rulesets?per_page=100")}
    tree = api("/git/trees/main?recursive=1")
    if tree.get("truncated"):
        raise SystemExit("Cannot determine which workflows are on main")
    ready = any(f["path"] == ".github/workflows/merge-source.yml" for f in tree["tree"])
    ok = True
    for policy in rulesets(ready):
        name = policy["name"]
        if name not in current and apply:
            current[name] = api("/rulesets", "POST", policy)
        if name not in current:
            print(f"Missing {name}")
            ok = False
            continue
        path = f"/rulesets/{current[name]['id']}"
        actual = api(path)
        # Read-only tokens may not see bypass actors on public rulesets.
        if "bypass_actors" not in actual and not apply:
            policy.pop("bypass_actors", None)
        elif not matches(actual.get("bypass_actors", []), policy.get("bypass_actors", [])):
            print(f"Review bypass actors in {name}")
            ok = False
            continue
        # Only migrate a policy this script wrote earlier, never overwrite custom rules.
        if apply and name == "protect-main" and not matches(actual, policy):
            bootstrap = rulesets(False)[1]
            earlier = [with_review(bootstrap), with_review(policy)]
            if ready:
                earlier.append(bootstrap)
            if any(matches(actual, old) for old in earlier):
                api(path, "PUT", policy)
                actual = api(path)
        if not matches(actual, policy):
            print(f"Review drift in {name}")
            ok = False
    return ok


def configure_environments() -> None:
    existing = {e["name"] for e in api("/environments?per_page=100")["environments"]}
    for name, kind, pattern in (("release", "tag", "v*"), ("macos-signing", "branch", "main")):
        path = f"/environments/{name}"
        if name not in existing:
            api(
                path,
                "PUT",
                {
                    "reviewers": [{"type": "User", "id": REVIEWER_ID}],
                    "deployment_branch_policy": {
                        "protected_branches": False,
                        "custom_branch_policies": True,
                    },
                    "can_admins_bypass": False,
                },
            )
        env = api(path)
        reviewers = [
            r["reviewer"]["id"]
            for rule in env["protection_rules"]
            if rule["type"] == "required_reviewers"
            for r in rule["reviewers"]
        ]
        if reviewers != [REVIEWER_ID] or not (env.get("deployment_branch_policy") or {}).get(
            "custom_branch_policies"
        ):
            raise SystemExit(f"Review existing protection for {name} before continuing")
        endpoint = path + "/deployment-branch-policies"
        ref = {"type": kind, "name": pattern}
        if api(endpoint)["total_count"] == 0:
            api(endpoint, "POST", ref)
        if not matches(api(endpoint)["branch_policies"], [ref]):
            raise SystemExit(f"Unexpected refs allowed on {name}")


def configure_security() -> None:
    api("/private-vulnerability-reporting", "PUT")
    api("/vulnerability-alerts", "PUT")
    api("/automated-security-fixes", "PUT")
    api(
        "",
        "PATCH",
        {
            "security_and_analysis": {
                "secret_scanning": {"status": "enabled"},
                "secret_scanning_push_protection": {"status": "enabled"},
            }
        },
    )
    api(
        "/actions/permissions/workflow",
        "PUT",
        {
            "default_workflow_permissions": "read",
            "can_approve_pull_request_reviews": False,
        },
    )
    api(
        "/actions/permissions/fork-pr-contributor-approval",
        "PUT",
        {
            "approval_policy": "all_external_contributors",
        },
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Apply with repository admin access")
    args = parser.parse_args()
    if not check_rules(args.apply):
        raise SystemExit(1)
    if args.apply:
        configure_environments()
        configure_security()
