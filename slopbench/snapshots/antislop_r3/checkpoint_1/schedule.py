"""Read backup schedules and evaluate their local trigger times."""

from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml


WEEKDAYS = {
    name: index
    for index, name in enumerate(("mon", "tue", "wed", "thu", "fri", "sat", "sun"))
}


@dataclass(frozen=True)
class Job:
    id: str
    kind: str
    at: time | datetime
    weekdays: frozenset[int] | None
    source: str
    exclude: tuple[str, ...]
    enabled: bool


@dataclass(frozen=True)
class Schedule:
    timezone: ZoneInfo
    jobs: tuple[Job, ...]


def read_schedule(path: Path) -> Schedule:
    """Load a version 1 YAML schedule with its configured defaults."""
    with path.open(encoding="utf-8") as stream:
        # Preserve plain HH:MM values, which YAML 1.1 can interpret as integers.
        document = yaml.load(stream, Loader=yaml.BaseLoader)

    timezone = ZoneInfo(document.get("timezone", "UTC"))
    jobs = []
    for entry in document["jobs"]:
        when = entry["when"]
        kind = when["kind"]
        jobs.append(
            Job(
                id=entry["id"],
                kind=kind,
                at=(
                    datetime.fromisoformat(when["at"]).replace(second=0, microsecond=0)
                    if kind == "once"
                    else time.fromisoformat(when["at"])
                ),
                weekdays=(
                    frozenset(WEEKDAYS[day.lower()] for day in when["days"])
                    if kind == "weekly"
                    else None
                ),
                source=entry["source"],
                exclude=tuple(entry.get("exclude", ())),
                enabled=entry.get("enabled", "true").lower() == "true",
            )
        )
    return Schedule(timezone, tuple(jobs))


def _in_window(wall_time: datetime, zone: ZoneInfo, start: datetime, end: datetime) -> bool:
    # A repeated local minute has two possible instants. A skipped minute has none.
    for fold in (0, 1):
        instant = wall_time.replace(tzinfo=zone, fold=fold).astimezone(UTC)
        if start <= instant <= end and instant.astimezone(zone).replace(tzinfo=None) == wall_time:
            return True
    return False


def is_due(job: Job, zone: ZoneInfo, start: datetime, end: datetime) -> bool:
    """Return whether an enabled job has a trigger in the inclusive UTC window."""
    if not job.enabled:
        return False
    if isinstance(job.at, datetime):
        return _in_window(job.at, zone, start, end)

    # Local dates can be one day ahead of or behind the UTC date.
    first_day = max(date.min.toordinal(), start.date().toordinal() - 1)
    last_day = min(date.max.toordinal(), end.date().toordinal() + 1)
    for ordinal in range(first_day, last_day + 1):
        day = date.fromordinal(ordinal)
        if job.weekdays is not None and day.weekday() not in job.weekdays:
            continue
        if _in_window(datetime.combine(day, job.at), zone, start, end):
            return True
    return False
