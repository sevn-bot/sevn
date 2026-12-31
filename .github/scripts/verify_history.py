"""Verify redacted Gitleaks results without printing any fields from the report."""

import json
import sys
from pathlib import Path

INVENTORY = Path(__file__).with_name("reviewed-findings.txt")
FINDINGS = 42


class ReviewError(ValueError):
    """Report only fixed messages and counts in public CI logs."""


def verify(status: int, report: object, inventory: str, history: set[str]) -> str:
    """Fail closed on scan errors, partial reports and changes to historical findings."""
    if status not in (0, FINDINGS):
        raise ReviewError("Gitleaks failed to complete.")
    if not isinstance(report, list) or bool(report) != (status == FINDINGS):
        raise ReviewError("The Gitleaks report and exit code disagree.")

    reviewed = [line for line in inventory.splitlines() if line and not line.startswith("#")]
    expected = set(reviewed)
    if not expected or len(expected) != len(reviewed):
        raise ReviewError("The inventory is empty or contains duplicate findings.")
    if any(row.partition(":")[0] not in history for row in expected):
        raise ReviewError("The inventory contains entries outside reviewed history.")

    found = set()
    for entry in report:
        if not isinstance(entry, dict) or not isinstance(entry.get("Fingerprint"), str):
            raise ReviewError("Malformed Gitleaks finding.")
        found.add(entry["Fingerprint"])
    if found != expected or len(found) != len(report):
        raise ReviewError(
            f"Secret scan needs review. {len(found - expected)} new, "
            f"{len(expected - found)} missing, {len(report) - len(found)} duplicate findings."
        )
    return f"Secret scan completed. {len(found)} reviewed historical findings, 0 new findings."


def main() -> int:
    try:
        _, status, report, history = sys.argv
        data = json.loads(Path(report).read_text(encoding="utf-8"))
        reviewed = INVENTORY.read_text(encoding="utf-8")
        commits = set(Path(history).read_text(encoding="ascii").splitlines())
        result = verify(int(status), data, reviewed, commits)
    except ReviewError as exc:
        print(f"::error::{exc}")
        return 1
    except (OSError, ValueError):
        print("::error::Cannot read the scan report or reviewed history.")
        return 1
    print(result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
