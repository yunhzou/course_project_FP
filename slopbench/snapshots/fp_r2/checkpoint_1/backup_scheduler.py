"""Simulate scheduled backups and write their event history to stdout."""

from __future__ import annotations

import argparse
import fnmatch
import json
import os
import re
import sys
from collections.abc import Iterator, Sequence
from dataclasses import asdict, dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
from enum import IntEnum, StrEnum
from pathlib import Path, PurePosixPath
from typing import ClassVar
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml


@dataclass(frozen=True)
class Error:
    message: str


class Kind(StrEnum):
    DAILY = "daily"
    WEEKLY = "weekly"
    ONCE = "once"


class Weekday(IntEnum):
    MON = 0
    TUE = 1
    WED = 2
    THU = 3
    FRI = 4
    SAT = 5
    SUN = 6


@dataclass(frozen=True)
class Daily:
    at: time
    kind: ClassVar[Kind] = Kind.DAILY


@dataclass(frozen=True)
class Weekly:
    at: time
    days: frozenset[Weekday]
    kind: ClassVar[Kind] = Kind.WEEKLY


@dataclass(frozen=True)
class Once:
    at: datetime
    kind: ClassVar[Kind] = Kind.ONCE


@dataclass(frozen=True)
class Exclusion:
    pattern: str
    matcher: re.Pattern[str]


@dataclass(frozen=True)
class Job:
    id: str
    when: Daily | Weekly | Once
    source: PurePosixPath
    exclude: tuple[Exclusion, ...]


@dataclass(frozen=True)
class DisabledJob:
    pass


@dataclass(frozen=True)
class Schedule:
    timezone: str
    jobs_total: int
    enabled_jobs: tuple[Job, ...]


@dataclass(frozen=True)
class Window:
    start: datetime
    end: datetime


@dataclass(frozen=True)
class ScheduleParsed:
    timezone: str
    jobs_total: int
    event: ClassVar[str] = "SCHEDULE_PARSED"


@dataclass(frozen=True)
class JobEligible:
    job_id: str
    kind: Kind
    now_local: str
    event: ClassVar[str] = "JOB_ELIGIBLE"


@dataclass(frozen=True)
class JobStarted:
    job_id: str
    exclude_count: int
    event: ClassVar[str] = "JOB_STARTED"


@dataclass(frozen=True)
class FileSelected:
    job_id: str
    path: str
    event: ClassVar[str] = "FILE_SELECTED"


@dataclass(frozen=True)
class FileExcluded:
    job_id: str
    path: str
    pattern: str
    event: ClassVar[str] = "FILE_EXCLUDED"


@dataclass(frozen=True)
class JobCompleted:
    job_id: str
    selected: int
    excluded: int
    event: ClassVar[str] = "JOB_COMPLETED"


Event = ScheduleParsed | JobEligible | JobStarted | FileSelected | FileExcluded | JobCompleted
WALL_TIME = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")
GLOB_TOKEN = re.compile(r"\[!?(?:\][^\]]*|[^\]]+)\]|\*{2,}/?|\*|\?|.", re.DOTALL)


class ScheduleLoader(yaml.SafeLoader):
    def resolve(self, kind, value, implicit):
        tag = super().resolve(kind, value, implicit)
        # Preserve plain wall times and ISO timestamps for the schedule parser.
        if tag == "tag:yaml.org,2002:timestamp" or (
            kind is yaml.ScalarNode and WALL_TIME.fullmatch(value)
        ):
            return "tag:yaml.org,2002:str"
        return tag


def glob_token_expression(token: re.Match[str]) -> str:
    value = token.group()
    if value == "*":
        return "[^/]*"
    if value == "?":
        return "[^/]"
    if value.startswith("**"):
        if not value.endswith("/"):
            return ".*"
        if token.start() == 0 or token.string[token.start() - 1] == "/":
            return "(?:[^/]+/)*"
        return ".*/"
    if len(value) > 1 and value.startswith("["):
        # Keep fnmatch's class and range handling, with the anchors removed.
        expression = fnmatch.translate(value).removeprefix("(?s:").rpartition(")")[0]
        return "(?!/)" + expression
    return re.escape(value)


def parse_exclusion(pattern: str) -> Exclusion:
    expression = "".join(map(glob_token_expression, GLOB_TOKEN.finditer(pattern)))
    return Exclusion(pattern, re.compile(expression, re.DOTALL))


def parse_time_rule(raw: object) -> Daily | Weekly | Once | Error:
    if not isinstance(raw, dict):
        return Error("when must be a mapping")
    kind, at = raw.get("kind"), raw.get("at")
    if kind == Kind.ONCE:
        if not isinstance(at, str) or not re.search(r"[Tt ]\d", at):
            return Error("once jobs require a local ISO timestamp")
        try:
            local = datetime.fromisoformat(at)
        except ValueError:
            return Error("once jobs require a local ISO timestamp")
        if local.tzinfo is not None:
            return Error("once jobs require a timestamp without a timezone")
        return Once(local.replace(second=0, microsecond=0))
    if kind not in (Kind.DAILY, Kind.WEEKLY):
        return Error("when.kind must be daily, weekly, or once")
    if not isinstance(at, str) or not WALL_TIME.fullmatch(at):
        return Error("daily and weekly jobs require an HH:MM wall time")
    wall_time = time.fromisoformat(at)
    if kind == Kind.DAILY:
        return Daily(wall_time)
    days = raw.get("days")
    if not isinstance(days, list) or any(not isinstance(day, str) for day in days):
        return Error("weekly jobs require a list of three-letter weekdays")
    try:
        return Weekly(wall_time, frozenset(Weekday[day.upper()] for day in days))
    except KeyError:
        return Error("weekly jobs require three-letter English weekdays")


def parse_source(raw: object) -> PurePosixPath | Error:
    if not isinstance(raw, str) or not raw.startswith("mount://"):
        return Error("source must start with mount://")
    path = PurePosixPath(raw.removeprefix("mount://"))
    if path.is_absolute():
        return Error("source must be relative to the mount")
    return path


def parse_job(raw: object) -> Job | DisabledJob | Error:
    if not isinstance(raw, dict) or not isinstance(raw.get("id"), str):
        return Error("each job must be a mapping with a string id")
    enabled, rules = raw.get("enabled", True), raw.get("exclude", [])
    tags = raw.get("tags", [])
    if not isinstance(enabled, bool):
        return Error("enabled must be a boolean")
    if not isinstance(rules, list) or any(not isinstance(rule, str) for rule in rules):
        return Error("exclude must be a list of glob strings")
    if not isinstance(tags, list) or any(not isinstance(tag, str) for tag in tags):
        return Error("tags must be a list of strings")
    when, source = parse_time_rule(raw.get("when")), parse_source(raw.get("source"))
    if isinstance(when, Error):
        return when
    if isinstance(source, Error):
        return source
    if not enabled:
        return DisabledJob()
    return Job(raw["id"], when, source, tuple(map(parse_exclusion, rules)))


def parse_schedule(document: str) -> Schedule | Error:
    try:
        raw = yaml.load(document, Loader=ScheduleLoader)
    except (yaml.YAMLError, ValueError) as error:
        return Error(f"invalid YAML schedule: {error}")
    if not isinstance(raw, dict) or type(raw.get("version")) is not int or raw["version"] != 1:
        return Error("schedule version must be 1")
    name, jobs = raw.get("timezone", "UTC"), raw.get("jobs")
    if not isinstance(name, str) or not isinstance(jobs, list):
        return Error("schedule requires a timezone name and a jobs list")
    parsed = tuple(map(parse_job, jobs))
    failure = next((job for job in parsed if isinstance(job, Error)), None)
    if failure is not None:
        return failure
    return Schedule(name, len(jobs), tuple(job for job in parsed if isinstance(job, Job)))


def parse_window(now: str, duration: str) -> Window | Error:
    try:
        iso_timestamp = now[:-1] + "+00:00" if now.endswith(("Z", "z")) else now
        timestamp = datetime.fromisoformat(iso_timestamp)
        if timestamp.tzinfo is None:
            return Error("--now requires a timezone offset")
        start = timestamp.astimezone(timezone.utc).replace(second=0, microsecond=0)
    except (ValueError, OverflowError):
        return Error("--now must be an ISO 8601 timestamp with a timezone offset")
    try:
        hours = Decimal(duration)
        if not hours.is_finite() or hours < 0:
            return Error("--duration must be a finite, nonnegative number of hours")
        if hours >= 24 * date.max.toordinal():
            return Error("--duration extends beyond the supported calendar")
        if hours * 60 < 1:
            return Window(start, start)
        numerator, denominator = hours.as_integer_ratio()
        return Window(start, start + timedelta(minutes=(numerator * 60) // denominator))
    except InvalidOperation:
        return Error("--duration must be a number of hours")
    except OverflowError:
        return Error("--duration extends beyond the supported calendar")


def in_window(wall: datetime, window: Window, zone: ZoneInfo) -> bool:
    # A local minute can occur twice during a rollback, or be skipped entirely.
    for fold in (0, 1):
        try:
            instant = wall.replace(tzinfo=zone, fold=fold).astimezone(timezone.utc)
            if window.start <= instant <= window.end:
                if instant.astimezone(zone).replace(tzinfo=None) == wall:
                    return True
        except OverflowError:
            continue
    return False


def window_dates(window: Window) -> Iterator[date]:
    # IANA offsets are shorter than one day in either direction.
    first = max(date.min.toordinal(), window.start.date().toordinal() - 1)
    last = min(date.max.toordinal(), window.end.date().toordinal() + 1)
    return map(date.fromordinal, range(first, last + 1))


def is_due(rule: Daily | Weekly | Once, window: Window, zone: ZoneInfo) -> bool:
    if isinstance(rule, Once):
        return in_window(rule.at, window, zone)
    dates = window_dates(window)
    if isinstance(rule, Weekly):
        if not rule.days:
            return False
        dates = (day for day in dates if Weekday(day.weekday()) in rule.days)
    return any(in_window(datetime.combine(day, rule.at), window, zone) for day in dates)


def due_jobs(schedule: Schedule, window: Window, zone: ZoneInfo) -> tuple[Job, ...]:
    jobs = (job for job in schedule.enabled_jobs if is_due(job.when, window, zone))
    return tuple(sorted(jobs, key=lambda job: job.id))


def local_now(window: Window, zone: ZoneInfo) -> str:
    local = window.start.astimezone(zone).replace(second=0, microsecond=0)
    # Some historical IANA offsets include seconds. Emit only ±HH:MM.
    timestamp = local.isoformat(timespec="seconds")
    offset = timestamp[19:25]
    return timestamp[:19] + ("Z" if offset in ("+00:00", "-00:00") else offset)


def file_event(job: Job, path: str) -> FileSelected | FileExcluded:
    match = next((rule for rule in job.exclude if rule.matcher.fullmatch(path)), None)
    return FileSelected(job.id, path) if match is None else FileExcluded(job.id, path, match.pattern)


def simulate_job(job: Job, paths: tuple[str, ...]) -> Iterator[Event]:
    yield JobStarted(job.id, len(job.exclude))
    events = tuple(file_event(job, path) for path in paths)
    yield from events
    excluded = sum(isinstance(event, FileExcluded) for event in events)
    yield JobCompleted(job.id, len(events) - excluded, excluded)


def event_line(event: Event) -> str:
    return json.dumps({"event": event.event, **asdict(event)}, separators=(",", ":"))


def walk_error(error: OSError) -> None:
    raise error


def read_source(mount: Path, source: PurePosixPath) -> tuple[str, ...] | Error:
    try:
        root = mount.resolve(strict=True)
        folder = root.joinpath(*source.parts).resolve(strict=True)
        if not folder.is_relative_to(root):
            return Error("source must be inside the mount")
        paths = (
            path.relative_to(folder).as_posix()
            for directory, _, names in os.walk(folder, onerror=walk_error)
            for name in names
            if (path := Path(directory, name)).is_file()
        )
        return tuple(sorted(paths))
    except (OSError, RuntimeError, ValueError) as error:
        return Error(f"cannot read source directory: {error}")


def run(schedule_path: Path, mount: Path, now: str, duration: str) -> Error | None:
    window = parse_window(now, duration)
    if isinstance(window, Error):
        return window
    try:
        schedule = parse_schedule(schedule_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError) as error:
        return Error(f"cannot read schedule: {error}")
    if isinstance(schedule, Error):
        return schedule
    try:
        zone = ZoneInfo(schedule.timezone)
        now_local = local_now(window, zone)
    except (ValueError, ZoneInfoNotFoundError):
        return Error(f"unknown schedule timezone: {schedule.timezone}")
    except OverflowError:
        return Error("--now falls outside the calendar in the schedule timezone")
    print(event_line(ScheduleParsed(schedule.timezone, schedule.jobs_total)))
    for job in due_jobs(schedule, window, zone):
        paths = read_source(mount, job.source)
        if isinstance(paths, Error):
            return Error(f"job {job.id}: {paths.message}")
        print(event_line(JobEligible(job.id, job.when.kind, now_local)))
        for event in simulate_job(job, paths):
            print(event_line(event))
    return None


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--schedule", type=Path, required=True)
    parser.add_argument("--now", required=True)
    parser.add_argument("--duration", default="24")
    parser.add_argument("--mount", type=Path, required=True)
    args = parser.parse_args(argv)
    error = run(args.schedule, args.mount, args.now, args.duration)
    if error is not None:
        print(error.message, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
