"""Recognize a single GitHub-verified Dependabot commit without granting a PR approval."""

import json
import re
import sys
from pathlib import Path
from typing import Any

REPO = "sevn-bot/sevn"
BOT = "dependabot[bot]"
BOT_ID = 49699333
BOT_EMAIL = "49699333+dependabot[bot]@users.noreply.github.com"
GITHUB_EMAIL = "noreply@github.com"


def eligible(
    pr: dict[str, Any],
    commit: dict[str, Any],
    reviews: list[dict[str, Any]],
    expected_head: str,
    *,
    parent_is_ancestor: bool,
) -> bool:
    """Check the net change is just this signed bump on the test branch."""
    if not parent_is_ancestor or not re.fullmatch("[0-9a-f]{40}", expected_head):
        return False
    author = pr.get("user") or {}
    head = pr.get("head") or {}
    base = pr.get("base") or {}
    if not (
        pr.get("state") == "open"
        and pr.get("draft") is False
        and author.get("login") == BOT
        and author.get("id") == BOT_ID
        and author.get("type") == "Bot"
        and (base.get("repo") or {}).get("full_name") == REPO
        and base.get("ref") == "test"
        and (head.get("repo") or {}).get("full_name") == REPO
        and (head.get("ref") or "").startswith("dependabot/")
        and head.get("sha") == expected_head == commit.get("sha")
        and pr.get("commits") == 1
    ):
        return False

    parents = commit.get("parents") or []
    if len(parents) != 1 or not re.fullmatch("[0-9a-f]{40}", parents[0].get("sha", "")):
        return False
    signed = commit.get("commit") or {}
    verification = signed.get("verification") or {}
    signer = commit.get("committer") or {}
    writer = commit.get("author") or {}
    # Only examine signed header lines. A matching string in the message proves nothing.
    header = (verification.get("payload") or "").partition("\n\n")[0].splitlines()
    if not (
        writer.get("login") == BOT
        and writer.get("id") == BOT_ID
        and signer.get("login") == "web-flow"
        and signer.get("id") == 19864447
        and (signed.get("author") or {}).get("email") == BOT_EMAIL
        and (signed.get("committer") or {}).get("email") == GITHUB_EMAIL
        and verification.get("verified") is True
        and verification.get("reason") == "valid"
        and (verification.get("signature") or "").startswith("-----BEGIN PGP SIGNATURE-----")
        and len(header) == 4
        and header[1] == "parent " + parents[0]["sha"]
        and header[2].startswith(f"author {BOT} <{BOT_EMAIL}> ")
        and header[3].startswith(f"committer GitHub <{GITHUB_EMAIL}> ")
    ):
        return False

    # GitHub returns reviews in chronological order. Comments do not lift a hold.
    latest = {}
    for review in reviews:
        if review["state"] in {"APPROVED", "CHANGES_REQUESTED"}:
            latest[review["user"]["login"]] = review["state"]
    return "CHANGES_REQUESTED" not in latest.values()


def main() -> None:
    _, directory, head, ancestry = sys.argv
    root = Path(directory)
    accepted = eligible(
        json.loads((root / "pr.json").read_text()),
        json.loads((root / "commit.json").read_text()),
        json.loads((root / "reviews.json").read_text()),
        head,
        parent_is_ancestor=ancestry == "true",
    )
    print(f"eligible={str(accepted).lower()}")


if __name__ == "__main__":
    main()
