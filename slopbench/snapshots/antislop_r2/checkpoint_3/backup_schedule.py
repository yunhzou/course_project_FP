"""Read schedules and evaluate their triggers on an inclusive time window."""

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml


WEEKDAYS = {
    name: index
    for index, name in enumerate(("mon", "tue", "wed", "thu", "fri", "sat", "sun"))
}


@dataclass(frozen=True)
class Strategy:
    kind: str
    max_pack_bytes: int = 1_048_576


@dataclass(frozen=True)
class Job:
    id: str
    enabled: bool
    kind: str
    at: time | datetime
    days: frozenset[int]
    source: str
    destination: str
    exclude: tuple[str, ...]
    strategy: Strategy | None = None


@dataclass(frozen=True)
class Schedule:
    timezone: ZoneInfo
    jobs: tuple[Job, ...]


def load_schedule(path: Path) -> Schedule:
    with path.open(encoding="utf-8") as stream:
        data = yaml.safe_load(stream)

    if data.get("version", 1) != 1:
        raise ValueError("schedule version must be 1")

    return Schedule(
        timezone=ZoneInfo(data.get("timezone", "UTC")),
        jobs=tuple(_parse_job(entry) for entry in data["jobs"]),
    )


def _parse_job(entry: dict) -> Job:
    when = entry["when"]
    kind = when["kind"]
    raw_at = when["at"]
    if kind == "once":
        at = raw_at if isinstance(raw_at, datetime) else datetime.fromisoformat(raw_at)
        if at.tzinfo is not None:
            raise ValueError("once triggers must use a timestamp without a timezone")
    elif kind in ("daily", "weekly"):
        at = datetime.strptime(raw_at, "%H:%M").time()
    else:
        raise ValueError(f"unknown trigger kind: {kind}")

    days = frozenset(WEEKDAYS[day.lower()] for day in when["days"]) if kind == "weekly" else frozenset()
    return Job(
        id=entry["id"],
        enabled=entry.get("enabled", True),
        kind=kind,
        at=at.replace(second=0, microsecond=0),
        days=days,
        source=entry["source"],
        destination=entry["destination"],
        exclude=tuple(entry.get("exclude", [])),
        strategy=_parse_strategy(entry["strategy"]) if "strategy" in entry else None,
    )


def _parse_strategy(entry: dict) -> Strategy:
    kind = entry["kind"]
    if kind in ("full", "verify"):
        return Strategy(kind)
    if kind != "pack":
        raise ValueError(f"unknown strategy kind: {kind}")

    limit = entry.get("options", {}).get("max_pack_bytes", Strategy.max_pack_bytes)
    if type(limit) is not int or limit < 0:
        raise ValueError("max_pack_bytes must be a nonnegative integer")
    return Strategy(kind, limit)


def _trigger_times(job: Job, calendar_days: range) -> Iterator[datetime]:
    if isinstance(job.at, datetime):
        yield job.at
        return

    for ordinal in calendar_days:
        day = date.fromordinal(ordinal)
        if job.kind == "daily" or day.weekday() in job.days:
            yield datetime.combine(day, job.at)


def due_jobs(schedule: Schedule, now: datetime, duration: timedelta) -> Iterator[Job]:
    """Yield each enabled job with a trigger in the window, in ID order."""
    start = now.astimezone(UTC)
    end = start + duration
    # Local dates can differ from UTC by a day, including during clock changes.
    calendar_days = range(
        max(date.min.toordinal(), start.date().toordinal() - 1),
        min(date.max.toordinal(), end.date().toordinal() + 1) + 1,
    )

    for job in sorted(schedule.jobs, key=lambda job: job.id):
        if job.enabled and any(
            _in_window(trigger, schedule.timezone, start, end)
            for trigger in _trigger_times(job, calendar_days)
        ):
            yield job


def _in_window(
    trigger: datetime, timezone: ZoneInfo, start: datetime, end: datetime
) -> bool:
    # A clock change can make a local time occur twice or skip it altogether.
    for fold in (0, 1):
        instant = trigger.replace(tzinfo=timezone, fold=fold).astimezone(UTC)
        if start <= instant <= end and instant.astimezone(timezone).replace(tzinfo=None) == trigger:
            return True
    return False
