"""Load schedules and evaluate local trigger times against a UTC window."""

import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

from ruamel.yaml import YAML


_WEEKDAYS = dict(zip(("mon", "tue", "wed", "thu", "fri", "sat", "sun"), range(7)))


@dataclass(frozen=True)
class Strategy:
    kind: str
    max_pack_bytes: int = 1_048_576

    @classmethod
    def from_yaml(cls, strategy: dict) -> "Strategy":
        kind = strategy["kind"]
        if kind in ("full", "verify"):
            return cls(kind)
        if kind != "pack":
            raise ValueError(f"Unknown strategy kind {kind!r}")

        options = strategy.get("options", {})
        if not isinstance(options, dict):
            raise ValueError("Pack strategy options must be a mapping")
        limit = options.get("max_pack_bytes", cls.max_pack_bytes)
        if type(limit) is not int or limit < 0:
            raise ValueError("max_pack_bytes must be a nonnegative integer")
        return cls(kind, limit)


@dataclass(frozen=True)
class Job:
    id: str
    enabled: bool
    kind: str
    at: time
    weekdays: frozenset[int]
    on_date: date | None
    source: str
    destination: str
    exclude: tuple[str, ...]
    strategy: Strategy | None = None

    @classmethod
    def from_yaml(cls, job: dict) -> "Job":
        when = job["when"]
        kind = when["kind"]
        at = when["at"]
        weekdays: frozenset[int] = frozenset()
        on_date = None

        if kind == "once":
            trigger = at if isinstance(at, datetime) else datetime.fromisoformat(at)
            if trigger.tzinfo is not None:
                raise ValueError(f"Job {job['id']!r} requires a local timestamp")
            on_date = trigger.date()
            at = trigger.time().replace(second=0, microsecond=0)
        elif kind in ("daily", "weekly"):
            if not isinstance(at, str) or not re.fullmatch(r"[0-9]{2}:[0-9]{2}", at):
                raise ValueError(f"Job {job['id']!r} requires an HH:MM time")
            at = time.fromisoformat(at)
            if kind == "weekly":
                weekdays = frozenset(_WEEKDAYS[day.lower()] for day in when["days"])
        else:
            raise ValueError(f"Unknown job kind {kind!r}")

        strategy = Strategy.from_yaml(job["strategy"]) if "strategy" in job else None
        return cls(
            id=job["id"],
            enabled=job.get("enabled", True),
            kind=kind,
            at=at,
            weekdays=weekdays,
            on_date=on_date,
            source=job["source"] if strategy is None else job.get("source", "mount://"),
            destination=job["destination"],
            exclude=tuple(job.get("exclude", ())),
            strategy=strategy,
        )

    def is_due(self, timezone: ZoneInfo, start: datetime, end: datetime) -> bool:
        """Return whether an occurrence falls inside the inclusive UTC window."""
        if not self.enabled:
            return False

        dates: Iterable[date]
        if self.on_date is not None:
            dates = (self.on_date,)
        else:
            # A local calendar date can be one day away from its UTC date.
            first = max(date.min.toordinal(), start.date().toordinal() - 1)
            last = min(date.max.toordinal(), end.date().toordinal() + 1)
            dates = map(date.fromordinal, range(first, last + 1))

        return any(
            _in_window(datetime.combine(day, self.at), timezone, start, end)
            for day in dates
            if self.kind != "weekly" or day.weekday() in self.weekdays
        )


def _in_window(
    wall_time: datetime, timezone: ZoneInfo, start: datetime, end: datetime
) -> bool:
    # A repeated wall minute can occur twice. A skipped minute fails the round trip.
    for fold in (0, 1):
        local_time = wall_time.replace(tzinfo=timezone, fold=fold)
        instant = local_time.astimezone(UTC)
        if (
            start <= instant <= end
            and instant.astimezone(timezone).replace(tzinfo=None) == wall_time
        ):
            return True
    return False


def load_schedule(path: Path) -> tuple[ZoneInfo, list[Job]]:
    """Read a version 1 YAML schedule and apply its defaults."""
    with path.open(encoding="utf-8") as stream:
        schedule = YAML(typ="safe").load(stream)

    if schedule["version"] != 1:
        raise ValueError("Schedule version must be 1")
    timezone = ZoneInfo(schedule.get("timezone", "UTC"))
    return timezone, [Job.from_yaml(job) for job in schedule["jobs"]]
