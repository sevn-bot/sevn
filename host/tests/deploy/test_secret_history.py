"""The secret scan must report exactly the historical findings it reviewed."""

import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / ".github/scripts/verify_history.py"
SPEC = importlib.util.spec_from_file_location("verify_history", SCRIPT)
assert SPEC and SPEC.loader
scan = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(scan)

OLD = "a" * 40
KNOWN = OLD + ":example.py:generic-api-key:1"
NEW = "b" * 40 + ":untrusted.py:generic-api-key:1"
REPORT = [{"Fingerprint": KNOWN}]


def test_exact_inventory_matches():
    assert "0 new findings" in scan.verify(42, REPORT, "# review\n" + KNOWN, {OLD})


@pytest.mark.parametrize(
    ("status", "report", "inventory"),
    [
        (1, REPORT, KNOWN),
        (0, REPORT, KNOWN),
        (42, [], KNOWN),
        (0, [], KNOWN),
        (0, [], ""),
        (42, [{}], KNOWN),
        (42, REPORT * 2, KNOWN),
        (42, REPORT, KNOWN + "\n" + KNOWN),
        (42, [{"Fingerprint": NEW}], NEW),
        (42, [{"Fingerprint": KNOWN + "0"}], KNOWN),
    ],
)
def test_incomplete_or_unreviewed_scan_fails(status, report, inventory):
    with pytest.raises(scan.ReviewError):
        scan.verify(status, report, inventory, {OLD})


def test_new_findings_do_not_reach_public_logs():
    with pytest.raises(scan.ReviewError, match="1 new") as error:
        scan.verify(42, [*REPORT, {"Fingerprint": NEW}], KNOWN, {OLD})
    assert NEW not in str(error.value)
