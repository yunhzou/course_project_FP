"""Read a YAML schedule and find jobs with a trigger in a time window."""

from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml


WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
ONE_DAY = timedelta(days=1)
DEFAULT_MAX_PACK_BYTES = 1_048_576


@dataclass(frozen=True)
class Strategy:
    kind: str
    max_pack_bytes: int = DEFAULT_MAX_PACK_BYTES


@dataclass(frozen=True)
class Job:
    id: str
    kind: str
    at: time | datetime
    days: frozenset[int]
    source: str
    destination: str
    exclude: tuple[str, ...]
    enabled: bool
    strategy: Strategy | None = None

    def is_due(self, start: datetime, end: datetime, timezone: ZoneInfo) -> bool:
        """Return whether an enabled job has at least one trigger in the window."""
        if not self.enabled:
            return False
        if isinstance(self.at, datetime):
            return occurs_in_window(self.at, start, end, timezone)

        day = start.astimezone(timezone).date()
        last_day = end.astimezone(timezone).date()
        while day <= last_day:
            if self.kind == "daily" or day.weekday() in self.days:
                local = datetime.combine(day, self.at)
                if occurs_in_window(local, start, end, timezone):
                    return True
            day += ONE_DAY
        return False


@dataclass(frozen=True)
class Schedule:
    timezone: ZoneInfo
    jobs: tuple[Job, ...]


def occurs_in_window(
    local: datetime, start: datetime, end: datetime, timezone: ZoneInfo
) -> bool:
    """Check both folds and skip local times omitted by a clock change."""
    for fold in (0, 1):
        instant = local.replace(tzinfo=timezone, fold=fold).astimezone(UTC)
        if start <= instant <= end:
            if instant.astimezone(timezone).replace(tzinfo=None) == local:
                return True
    return False


def read_schedule(path: Path) -> Schedule:
    """Load a version 1 schedule, applying its job and timezone defaults."""
    with path.open(encoding="utf-8") as stream:
        data = yaml.safe_load(stream)

    if not isinstance(data, dict) or data.get("version") != 1:
        raise ValueError("schedule version must be 1")
    return Schedule(
        timezone=ZoneInfo(data.get("timezone", "UTC")),
        jobs=tuple(parse_job(job) for job in data["jobs"]),
    )


def parse_job(data: dict) -> Job:
    when = data["when"]
    kind = when["kind"]
    at = when["at"]
    days = frozenset()
    if kind == "once":
        if isinstance(at, str):
            at = datetime.fromisoformat(at)
        if not isinstance(at, datetime) or at.tzinfo is not None:
            raise ValueError("a once job requires a timestamp without a timezone")
        at = at.replace(second=0, microsecond=0)
    elif kind in ("daily", "weekly"):
        at = datetime.strptime(at, "%H:%M").time()
        if kind == "weekly":
            days = frozenset(WEEKDAYS.index(day.casefold()) for day in when["days"])
    else:
        raise ValueError(f"unknown schedule kind {kind!r}")

    strategy = parse_strategy(data["strategy"]) if "strategy" in data else None
    destination = data["destination"]
    if not isinstance(destination, str) or not destination.startswith("backup://"):
        raise ValueError(f"expected a backup:// destination, got {destination!r}")
    return Job(
        id=data["id"],
        kind=kind,
        at=at,
        days=days,
        source=data["source"] if strategy is None else data.get("source", "mount://"),
        destination=destination,
        exclude=tuple(data.get("exclude", ())),
        enabled=data.get("enabled", True),
        strategy=strategy,
    )


def parse_strategy(data: dict) -> Strategy:
    kind = data["kind"]
    if kind not in ("full", "pack", "verify"):
        raise ValueError(f"unknown strategy kind {kind!r}")
    options = data.get("options", {})
    if not isinstance(options, dict):
        raise ValueError("strategy options must be a mapping")
    if kind != "pack":
        return Strategy(kind)

    limit = options.get("max_pack_bytes", DEFAULT_MAX_PACK_BYTES)
    if type(limit) is not int or limit < 0:
        raise ValueError("max_pack_bytes must be a non-negative integer")
    return Strategy(kind, limit)
