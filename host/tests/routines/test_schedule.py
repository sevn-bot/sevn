"""Schedule presets and civil-time semantics for plan 0050."""

from datetime import datetime
from importlib import import_module

import pytest


@pytest.mark.parametrize(
    ("preset", "cron"),
    [
        ("hourly@15", "15 * * * *"),
        ("daily@09:30", "30 9 * * *"),
        ("weekdays@09:30", "30 9 * * 1-5"),
        ("weekly@1 09:30", "30 9 * * 1"),
        ("monthly@17 09:30", "30 9 17 * *"),
    ],
)
def test_presets_compile(preset: str, cron: str) -> None:
    schedule = import_module("sevn.routines.schedule")
    assert schedule.compile_preset(preset) == cron


@pytest.mark.parametrize(
    ("cron", "zone", "message"),
    [
        ("* * 30 2 *", "UTC", "cron"),
        ("30 2 * * *", "Mars/Olympus", "timezone"),
    ],
)
def test_invalid_cron_and_tz_rejected(cron: str, zone: str, message: str) -> None:
    schedule = import_module("sevn.routines.schedule")
    with pytest.raises(ValueError, match=message):
        schedule.next_cron_run(cron, zone, datetime.fromisoformat("2026-03-28T12:00:00+00:00"))


@pytest.mark.parametrize(
    ("start", "cron", "expected"),
    [
        ("2026-03-28T12:00:00+00:00", "0 9 * * *", "2026-03-29T07:00:00+00:00"),
        ("2026-10-24T12:00:00+00:00", "0 9 * * *", "2026-10-25T08:00:00+00:00"),
    ],
)
def test_next_run_respects_tz_and_dst(start: str, cron: str, expected: str) -> None:
    schedule = import_module("sevn.routines.schedule")
    assert schedule.next_cron_run(cron, "Europe/Amsterdam", datetime.fromisoformat(start)) == (
        datetime.fromisoformat(expected)
    )


@pytest.mark.parametrize(
    ("start", "expected"),
    [
        ("2026-03-28T12:00:00+00:00", "2026-03-29T01:00:00+00:00"),
        ("2026-10-24T12:00:00+00:00", "2026-10-25T00:30:00+00:00"),
        ("2026-10-25T00:30:00+00:00", "2026-10-26T01:30:00+00:00"),
    ],
)
def test_dst_nonexistent_and_repeated_times(start: str, expected: str) -> None:
    schedule = import_module("sevn.routines.schedule")
    assert schedule.next_cron_run(
        "30 2 * * *", "Europe/Amsterdam", datetime.fromisoformat(start)
    ) == (datetime.fromisoformat(expected))


@pytest.mark.parametrize(
    ("macro", "cron"),
    [
        ("@hourly", "0 * * * *"),
        ("@daily", "0 0 * * *"),
        ("@midnight", "0 0 * * *"),
        (" @Weekly ", "0 0 * * 0"),
        ("@monthly", "0 0 1 * *"),
        ("@yearly", "0 0 1 1 *"),
    ],
)
def test_cron_macros_are_accepted(macro: str, cron: str) -> None:
    schedule = import_module("sevn.routines.schedule")
    assert schedule.validate_cron(macro) == cron


@pytest.mark.parametrize("bad", ["@fortnightly", "@", "daily@25:00", "sometimes@09:00"])
def test_unknown_macros_and_presets_are_rejected(bad: str) -> None:
    schedule = import_module("sevn.routines.schedule")
    with pytest.raises(ValueError, match="invalid cron"):
        schedule.validate_cron(bad)
