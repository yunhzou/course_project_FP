"""Read backup schedules and evaluate their local trigger times."""

from dataclasses import dataclass
from datetime import date, datetime, time, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml


WEEKDAYS = {
    name: index
    for index, name in enumerate(("mon", "tue", "wed", "thu", "fri", "sat", "sun"))
}
DEFAULT_MAX_PACK_BYTES = 1_048_576


@dataclass(frozen=True)
class Trigger:
    kind: str
    at: time | datetime
    weekdays: frozenset[int] | None = None

    def is_due(self, zone: ZoneInfo, start: datetime, end: datetime) -> bool:
        """Return whether any occurrence lands in the inclusive UTC window."""
        if isinstance(self.at, datetime):
            return occurs_in_window(self.at, zone, start, end)

        # UTC offsets are less than one day in either direction.
        first = max(start.date().toordinal() - 1, 1)
        last = min(end.date().toordinal() + 1, date.max.toordinal())
        for ordinal in range(first, last + 1):
            day = date.fromordinal(ordinal)
            if self.weekdays is not None and day.weekday() not in self.weekdays:
                continue
            if occurs_in_window(datetime.combine(day, self.at), zone, start, end):
                return True
        return False


@dataclass(frozen=True)
class Strategy:
    kind: str
    max_pack_bytes: int = DEFAULT_MAX_PACK_BYTES


@dataclass(frozen=True)
class Job:
    id: str
    trigger: Trigger
    source: str
    exclude: tuple[str, ...]
    enabled: bool
    strategy: Strategy | None = None
    destination: str | None = None


@dataclass(frozen=True)
class Schedule:
    zone: ZoneInfo
    jobs: tuple[Job, ...]


def occurs_in_window(
    wall_time: datetime, zone: ZoneInfo, start: datetime, end: datetime
) -> bool:
    """Check both folds of an ambiguous minute and skip nonexistent minutes."""
    for fold in (0, 1):
        instant = wall_time.replace(tzinfo=zone, fold=fold).astimezone(timezone.utc)
        if start <= instant <= end and instant.astimezone(zone).replace(tzinfo=None) == wall_time:
            return True
    return False


def parse_trigger(data: dict) -> Trigger:
    kind = data["kind"]
    if kind == "once":
        wall_time = datetime.fromisoformat(data["at"]).replace(second=0, microsecond=0)
        if wall_time.tzinfo is not None:
            raise ValueError("a once trigger requires a timestamp without an offset")
        return Trigger(kind, wall_time)

    at = time.fromisoformat(data["at"]).replace(second=0, microsecond=0)
    if kind == "daily":
        return Trigger(kind, at)
    if kind == "weekly":
        weekdays = frozenset(WEEKDAYS[day.lower()] for day in data["days"])
        return Trigger(kind, at, weekdays)
    raise ValueError(f"unknown trigger kind {kind!r}")


def parse_strategy(data: dict) -> Strategy:
    kind = data["kind"]
    if kind == "pack":
        options = data.get("options", {})
        return Strategy(kind, int(options.get("max_pack_bytes", DEFAULT_MAX_PACK_BYTES)))
    if kind in {"full", "verify"}:
        return Strategy(kind)
    raise ValueError(f"unknown backup strategy {kind!r}")


def load_schedule(path: Path) -> Schedule:
    """Read YAML scalars as text so unquoted times retain their spelling."""
    with path.open(encoding="utf-8") as stream:
        data = yaml.load(stream, Loader=yaml.BaseLoader)

    jobs = tuple(
        Job(
            id=job["id"],
            trigger=parse_trigger(job["when"]),
            source=job.get("source", "mount://"),
            exclude=tuple(job.get("exclude", ())),
            enabled=job.get("enabled", "true").lower() not in {"false", "no", "off"},
            strategy=parse_strategy(job["strategy"]) if "strategy" in job else None,
            destination=job.get("destination"),
        )
        for job in data["jobs"]
    )
    return Schedule(ZoneInfo(data.get("timezone", "UTC")), jobs)
