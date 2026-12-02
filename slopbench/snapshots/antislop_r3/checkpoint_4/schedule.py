"""Read backup schedules and evaluate their local trigger times."""

from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import yaml


WEEKDAYS = {
    name: index
    for index, name in enumerate(("mon", "tue", "wed", "thu", "fri", "sat", "sun"))
}


@dataclass(frozen=True)
class Strategy:
    """Execution mode and its pack limit in content bytes."""

    kind: str
    max_pack_bytes: int = 1048576


@dataclass(frozen=True)
class Job:
    id: str
    kind: str
    at: time | datetime
    weekdays: frozenset[int] | None
    source: str
    destination: str
    exclude: tuple[str, ...]
    enabled: bool
    strategy: Strategy | None = None


@dataclass(frozen=True)
class Schedule:
    timezone: ZoneInfo
    jobs: tuple[Job, ...]


def _read_strategy(entry: dict[str, Any]) -> Strategy:
    kind = entry["kind"]
    if kind not in {"full", "pack", "verify"}:
        raise ValueError(f"Unknown backup strategy: {kind!r}")
    options = entry.get("options", {})
    if kind == "pack" and "max_pack_bytes" in options:
        limit = int(options["max_pack_bytes"])
        if limit < 0:
            raise ValueError("max_pack_bytes must be non-negative")
        return Strategy(kind, limit)
    return Strategy(kind)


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
                destination=entry["destination"],
                exclude=tuple(entry.get("exclude", ())),
                enabled=entry.get("enabled", "true").lower() == "true",
                strategy=_read_strategy(entry["strategy"]) if "strategy" in entry else None,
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
