"""Routine presets and trigger calculations in civil time."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from croniter import croniter  # pyright: ignore[reportMissingTypeStubs]

from sevn.domain.cron import expand, parse

_MINUTE = timedelta(minutes=1)
_DAYS = {"sun": 0, "mon": 1, "tue": 2, "wed": 3, "thu": 4, "fri": 5, "sat": 6}


def compile_preset(preset: str) -> str:
    """Compile the routine editor's supported preset syntax to five-field cron."""
    kind, separator, value = preset.partition("@")
    if separator != "@":
        raise ValueError("invalid cron preset")
    if kind == "hourly" and re.fullmatch(r"\d{1,2}", value) and int(value) < 60:
        return f"{int(value)} * * * *"
    weekday, day = "*", "*"
    if kind in {"weekly", "monthly"}:
        selector, space, value = value.partition(" ")
        if space == "" or selector == "":
            raise ValueError("invalid cron preset")
        if kind == "weekly":
            weekday = str(_DAYS.get(selector.lower(), selector))
            if len(weekday) != 1 or weekday not in "0123456":
                raise ValueError("invalid cron weekday")
        elif re.fullmatch(r"\d{1,2}", selector) and 1 <= int(selector) <= 31:
            day = str(int(selector))
        else:
            raise ValueError("invalid cron day")
    elif kind == "weekdays":
        weekday = "1-5"
    elif kind != "daily":
        raise ValueError("invalid cron preset")
    match = re.fullmatch(r"(\d{1,2}):(\d{2})", value)
    if match is None:
        raise ValueError("invalid cron time")
    hour, minute = (int(part) for part in match.groups())
    if hour > 23 or minute > 59:
        raise ValueError("invalid cron time")
    return f"{minute} {hour} {day} * {weekday}"


def timezone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError("unknown timezone") from None


def validate_cron(expression: str) -> str:
    cron = expand(expression)
    if "@" in cron:
        cron = compile_preset(cron)
    if not croniter.is_valid(cron):
        raise ValueError("invalid cron")
    try:
        parse(cron)
    except ValueError as exc:
        raise ValueError(f"invalid cron: {exc}") from None
    return cron


def _utc_wall(moment: datetime, zone: ZoneInfo) -> datetime:
    """Resolve the first occurrence, advancing nonexistent slots to the next valid minute."""
    while True:
        utc = moment.replace(tzinfo=zone, fold=0).astimezone(UTC)
        if utc.astimezone(zone).replace(tzinfo=None) == moment:
            return utc
        moment += _MINUTE


def next_cron_run(cron: str, tz: str, after: datetime) -> datetime:
    expression = validate_cron(cron)
    zone = timezone(tz)
    after = utc(after)
    cursor = croniter(expression, after.astimezone(zone).replace(tzinfo=None))
    while True:
        local = cursor.get_next(datetime)
        found = _utc_wall(local, zone)
        if found > after:
            return found


@dataclass(frozen=True)
class Occurrences:
    latest: datetime
    following: datetime | None
    count: int


def occurrences(
    kind: str,
    *,
    slot: datetime,
    now: datetime,
    cron: str,
    tz: str,
    interval_s: int | None,
) -> Occurrences:
    """Count elapsed slots and return the most recent slot and following cursor."""
    slot, now = utc(slot), utc(now)
    if kind == "once":
        return Occurrences(slot, None, 1)
    if interval_s is not None and kind == "interval":
        length = timedelta(seconds=interval_s)
        latest = slot + ((now - slot) // length) * length
        return Occurrences(latest, latest + length, (latest - slot) // length + 1)
    zone = timezone(tz)
    cursor = croniter(cron, slot.astimezone(zone).replace(tzinfo=None))
    latest = slot
    count = 1
    while True:
        local = cursor.get_next(datetime)
        following = _utc_wall(local, zone)
        if following > now:
            return Occurrences(latest, following, count)
        if following > latest:
            latest = following
            count += 1


def utc(moment: datetime) -> datetime:
    if moment.tzinfo is None:
        return moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC)
