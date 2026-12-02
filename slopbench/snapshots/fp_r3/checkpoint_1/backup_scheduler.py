"""Evaluate a backup schedule and print the simulated runs as JSON Lines."""

from __future__ import annotations

import argparse
import fnmatch
import json
import os
import re
import sys
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
from enum import Enum, IntEnum
from fractions import Fraction
from pathlib import Path, PurePosixPath
from typing import ClassVar, Iterator
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml


@dataclass(frozen=True)
class Error:
    message: str


class Kind(Enum):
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

    def on(self, day: date) -> datetime:
        return datetime.combine(day, self.at)


@dataclass(frozen=True)
class Weekly:
    at: time
    days: frozenset[Weekday]
    kind: ClassVar[Kind] = Kind.WEEKLY

    def on(self, day: date) -> datetime | None:
        if Weekday(day.weekday()) in self.days:
            return datetime.combine(day, self.at)
        return None


@dataclass(frozen=True)
class Once:
    at: datetime
    kind: ClassVar[Kind] = Kind.ONCE


@dataclass(frozen=True)
class Exclusion:
    pattern: str
    regex: re.Pattern[str]


@dataclass(frozen=True)
class Job:
    id: str
    when: Daily | Weekly | Once
    source: PurePosixPath
    exclusions: tuple[Exclusion, ...]


@dataclass(frozen=True)
class DisabledJob:
    id: str


@dataclass(frozen=True)
class Schedule:
    timezone: ZoneInfo
    jobs: tuple[Job | DisabledJob, ...]


@dataclass(frozen=True)
class Window:
    start: datetime
    end: datetime


class ScheduleLoader(yaml.SafeLoader):
    def resolve(self, kind, value, implicit):
        tag = super().resolve(kind, value, implicit)
        if tag == "tag:yaml.org,2002:timestamp" or (
            tag == "tag:yaml.org,2002:int" and re.fullmatch(r"\d{2}:\d{2}", value)
        ):
            return "tag:yaml.org,2002:str"
        return tag


def parse_timestamp(raw: object) -> datetime | Error:
    if not isinstance(raw, str) or not re.search(r"[Tt ]\d", raw):
        return Error("expected an ISO 8601 timestamp")
    try:
        return datetime.fromisoformat(raw).replace(second=0, microsecond=0)
    except ValueError:
        return Error("expected an ISO 8601 timestamp")


def parse_window(now: str, duration: str) -> Window | Error:
    timestamp = parse_timestamp(now)
    if isinstance(timestamp, Error) or timestamp.tzinfo is None:
        return Error("--now must be an ISO 8601 timestamp with a timezone")
    try:
        hours = Decimal(duration)
    except InvalidOperation:
        return Error("--duration must be a finite nonnegative number")
    if not hours.is_finite() or hours < 0:
        return Error("--duration must be a finite nonnegative number")
    if hours > date.max.toordinal() * 24:
        return Error("simulation window is outside the supported date range")
    try:
        start = timestamp.astimezone(UTC).replace(second=0, microsecond=0)
        end = start + timedelta(minutes=int(Fraction(hours) * 60))
    except OverflowError:
        return Error("simulation window is outside the supported date range")
    return Window(start, end)


def parse_trigger(raw: object) -> Daily | Weekly | Once | Error:
    if not isinstance(raw, dict):
        return Error("when must be a mapping")
    try:
        kind = Kind(raw.get("kind"))
    except ValueError:
        return Error("when.kind must be daily, weekly, or once")
    at = raw.get("at")
    if kind is Kind.ONCE:
        timestamp = parse_timestamp(at)
        if isinstance(timestamp, Error) or timestamp.tzinfo is not None:
            return Error("when.at must be an ISO 8601 timestamp without a timezone")
        return Once(timestamp)
    if not isinstance(at, str) or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", at):
        return Error("when.at must be a 24-hour time in HH:MM format")
    at_time = time.fromisoformat(at)
    if kind is Kind.DAILY:
        return Daily(at_time)
    days = raw.get("days")
    if not isinstance(days, list) or any(not isinstance(day, str) for day in days):
        return Error("when.days must be a list of three-letter weekday names")
    try:
        return Weekly(at_time, frozenset(Weekday[day.upper()] for day in days))
    except KeyError:
        return Error("when.days must contain only Mon, Tue, Wed, Thu, Fri, Sat, or Sun")


GLOB_TOKENS = re.compile(r"(?<![^/])\*\*/|\*+|\?|\[!?\]?[^\]]*\]|.", re.DOTALL)


def glob_fragment(token: str) -> str:
    if token == "**/":
        return "(?:[^/]+/)*"
    if token == "*":
        return "[^/]*"
    if token == "?":
        return "[^/]"
    if token.startswith("**"):
        return ".*"
    if token.startswith("["):
        # Keep fnmatch's class and range handling, with a separate slash guard.
        translated = fnmatch.translate(token).rsplit("\\", 1)[0]
        return "(?!/)" + translated
    return re.escape(token)


def compile_exclusion(pattern: str) -> Exclusion:
    expression = "".join(glob_fragment(token) for token in GLOB_TOKENS.findall(pattern))
    return Exclusion(pattern, re.compile(expression, re.DOTALL))


def parse_job(raw: object) -> Job | DisabledJob | Error:
    if not isinstance(raw, dict):
        return Error("job must be a mapping")
    job_id = raw.get("id")
    if not isinstance(job_id, str):
        return Error("id must be a string")
    enabled = raw.get("enabled", True)
    if not isinstance(enabled, bool):
        return Error("enabled must be a boolean")
    trigger = parse_trigger(raw.get("when"))
    if isinstance(trigger, Error):
        return trigger
    source = raw.get("source")
    if not isinstance(source, str) or not source.startswith("mount://"):
        return Error("source must start with mount://")
    relative = PurePosixPath(source.removeprefix("mount://"))
    if relative.is_absolute() or "\0" in source:
        return Error("source must be a relative path within the mount")
    patterns = raw.get("exclude", [])
    if not isinstance(patterns, list) or any(not isinstance(pattern, str) for pattern in patterns):
        return Error("exclude must be a list of glob strings")
    tags = raw.get("tags", [])
    if not isinstance(tags, list) or any(not isinstance(tag, str) for tag in tags):
        return Error("tags must be a list of strings")
    if not enabled:
        return DisabledJob(job_id)
    return Job(job_id, trigger, relative, tuple(map(compile_exclusion, patterns)))


def parse_schedule(document: str) -> Schedule | Error:
    try:
        raw = yaml.load(document, Loader=ScheduleLoader)
    except yaml.YAMLError as error:
        return Error(str(error))
    if not isinstance(raw, dict) or type(raw.get("version")) is not int or raw["version"] != 1:
        return Error("schedule must be a mapping with version: 1")
    zone_name = raw.get("timezone", "UTC")
    if not isinstance(zone_name, str):
        return Error("timezone must be an IANA timezone name")
    try:
        zone = ZoneInfo(zone_name)
    except (ValueError, ZoneInfoNotFoundError):
        return Error(f"unknown timezone {zone_name!r}")
    if not isinstance(raw.get("jobs"), list):
        return Error("jobs must be a list")
    jobs = tuple(map(parse_job, raw["jobs"]))
    for index, job in enumerate(jobs, start=1):
        if isinstance(job, Error):
            return Error(f"job {index}: {job.message}")
    return Schedule(zone, tuple(job for job in jobs if not isinstance(job, Error)))


def local_instants(wall_time: datetime, zone: ZoneInfo) -> Iterator[datetime]:
    # Round-trip to skip nonexistent wall times and consider both DST folds.
    for fold in (0, 1):
        try:
            instant = wall_time.replace(tzinfo=zone, fold=fold).astimezone(UTC)
            local = instant.astimezone(zone)
        except OverflowError:
            continue
        if local.replace(tzinfo=None) == wall_time and local.fold == fold:
            yield instant.replace(second=0, microsecond=0)


def wall_times(trigger: Daily | Weekly | Once, window: Window) -> Iterator[datetime]:
    if isinstance(trigger, Once):
        yield trigger.at
        return
    if isinstance(trigger, Weekly) and not trigger.days:
        return
    # IANA UTC offsets are less than a day in magnitude.
    first_day = max(date.min.toordinal(), window.start.date().toordinal() - 1)
    last_day = min(date.max.toordinal(), window.end.date().toordinal() + 1)
    for ordinal in range(first_day, last_day + 1):
        wall_time = trigger.on(date.fromordinal(ordinal))
        if wall_time is not None:
            yield wall_time


def eligible_jobs(schedule: Schedule, window: Window) -> Iterator[Job]:
    active_jobs = (job for job in schedule.jobs if isinstance(job, Job))
    for job in sorted(active_jobs, key=lambda job: job.id):
        if any(
            window.start <= instant <= window.end
            for wall_time in wall_times(job.when, window)
            for instant in local_instants(wall_time, schedule.timezone)
        ):
            yield job


def json_line(event: str, **fields: str | int) -> str:
    return json.dumps({"event": event, **fields}, separators=(",", ":"))


def matching_exclusion(path: str, exclusions: tuple[Exclusion, ...]) -> Exclusion | None:
    return next((rule for rule in exclusions if rule.regex.fullmatch(path)), None)


def format_local_minute(local: datetime) -> str:
    # Some historical IANA offsets include seconds, which the event format omits.
    offset = local.utcoffset()
    assert offset is not None
    offset_minutes = int(offset / timedelta(minutes=1))
    return local.replace(
        second=0,
        microsecond=0,
        tzinfo=timezone(timedelta(minutes=offset_minutes)),
    ).isoformat()


def job_events(job: Job, now_local: datetime, paths: tuple[str, ...]) -> Iterator[str]:
    yield json_line(
        "JOB_ELIGIBLE",
        job_id=job.id,
        kind=job.when.kind.value,
        now_local=format_local_minute(now_local),
    )
    yield json_line("JOB_STARTED", job_id=job.id, exclude_count=len(job.exclusions))
    # Classify files once, in the order their events are emitted.
    matches = tuple((path, matching_exclusion(path, job.exclusions)) for path in sorted(paths))
    for path, rule in matches:
        if rule is None:
            yield json_line("FILE_SELECTED", job_id=job.id, path=path)
        else:
            yield json_line("FILE_EXCLUDED", job_id=job.id, path=path, pattern=rule.pattern)
    excluded = sum(rule is not None for _, rule in matches)
    yield json_line("JOB_COMPLETED", job_id=job.id, selected=len(matches) - excluded, excluded=excluded)


def raise_walk_error(error: OSError) -> None:
    raise error


def read_source(mount: Path, relative: PurePosixPath) -> tuple[str, ...] | Error:
    try:
        root = mount.resolve()
        source = root.joinpath(*relative.parts).resolve()
        if not source.is_relative_to(root):
            return Error(f"source {relative} resolves outside the mount")
        return tuple(
            path.relative_to(source).as_posix()
            for directory, _, names in os.walk(source, onerror=raise_walk_error)
            for name in names
            if (path := Path(directory, name)).is_file()
        )
    except (OSError, RuntimeError) as error:
        return Error(str(error))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--schedule", required=True, type=Path)
    parser.add_argument("--now", required=True)
    parser.add_argument("--duration", default="24")
    parser.add_argument("--mount", required=True, type=Path)
    args = parser.parse_args()

    window = parse_window(args.now, args.duration)
    if isinstance(window, Error):
        parser.error(window.message)
    try:
        document = args.schedule.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        parser.error(str(error))
    schedule = parse_schedule(document)
    if isinstance(schedule, Error):
        parser.error(schedule.message)

    print(json_line("SCHEDULE_PARSED", timezone=schedule.timezone.key, jobs_total=len(schedule.jobs)))
    try:
        now_local = window.start.astimezone(schedule.timezone)
    except OverflowError:
        parser.error("--now is outside the supported date range in the schedule timezone")
    for job in eligible_jobs(schedule, window):
        paths = read_source(args.mount, job.source)
        if isinstance(paths, Error):
            parser.error(f"{job.id}: {paths.message}")
        for event in job_events(job, now_local, paths):
            print(event)
    return 0


if __name__ == "__main__":
    sys.exit(main())
