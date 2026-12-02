"""Simulate scheduled backups and write their event history to stdout."""

from __future__ import annotations

import argparse
import fnmatch
import json
import os
import re
import sys
from collections.abc import Iterable, Iterator
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation, localcontext
from enum import IntEnum, StrEnum
from pathlib import Path, PurePosixPath
from typing import ClassVar
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml


@dataclass(frozen=True)
class InputError:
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


Trigger = Daily | Weekly | Once


@dataclass(frozen=True)
class Exclusion:
    pattern: str
    matcher: re.Pattern[str]


@dataclass(frozen=True)
class Job:
    id: str
    trigger: Trigger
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


@dataclass(frozen=True)
class Occurrence:
    job: Job
    local_time: datetime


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


class ScheduleLoader(yaml.SafeLoader):
    def resolve(self, kind: type, value: str, implicit: tuple[bool, bool]) -> str:
        tag = super().resolve(kind, value, implicit)
        # Keep bare HH:MM values as strings instead of YAML 1.1 sexagesimal integers.
        if tag == "tag:yaml.org,2002:int" and ":" in value:
            return "tag:yaml.org,2002:str"
        return tag


GLOB_TOKENS = re.compile(r"(?<![^/])\*{2,}/|\*+|\?|\[!?\]?[^\]]*\]|.", re.DOTALL)


def compile_exclusion(pattern: str) -> Exclusion:
    def translate(token: re.Match[str]) -> str:
        value = token[0]
        if value == "*":
            return "[^/]*"
        if value.startswith("**"):
            return "(?:.*/)?" if value.endswith("/") else ".*"
        if value == "?":
            return "[^/]"
        if len(value) > 1 and value.startswith("["):
            translated = fnmatch.translate(value).removesuffix(r"\Z").removesuffix(r"\z")
            return "(?!/)" + translated
        return re.escape(value)

    expression = "".join(map(translate, GLOB_TOKENS.finditer(pattern)))
    return Exclusion(pattern, re.compile(expression, re.DOTALL))


def parse_timestamp(raw: object) -> datetime | InputError:
    if isinstance(raw, datetime):
        parsed = raw
    elif isinstance(raw, str):
        try:
            if not re.search(r"[Tt ]", raw):
                return InputError("expected an ISO 8601 date and time")
            parsed = datetime.fromisoformat(raw[:-1] + "Z" if raw.endswith("z") else raw)
        except ValueError:
            return InputError("expected an ISO 8601 date and time")
    else:
        return InputError("expected an ISO 8601 date and time")
    return parsed.replace(second=0, microsecond=0)


def parse_window(now: str, duration: str) -> Window | InputError:
    timestamp = parse_timestamp(now)
    if isinstance(timestamp, InputError) or timestamp.tzinfo is None:
        return InputError("--now must be an ISO 8601 timestamp with a UTC offset")

    try:
        hours = Decimal(duration)
    except InvalidOperation:
        return InputError("--duration must be a finite, nonnegative number of hours")
    if not hours.is_finite() or hours < 0:
        return InputError("--duration must be a finite, nonnegative number of hours")

    try:
        start = timestamp.astimezone(UTC)
        if hours > timedelta.max.days * 24:
            return InputError("simulation window is outside the supported date range")
        with localcontext() as context:
            context.prec = len(hours.as_tuple().digits) + 2
            minutes = int(hours * 60)
        return Window(start, start + timedelta(minutes=minutes))
    except OverflowError:
        return InputError("simulation window is outside the supported date range")


def parse_trigger(raw: object) -> Trigger | InputError:
    if not isinstance(raw, dict):
        return InputError("when must be a mapping")
    kind, at = raw.get("kind"), raw.get("at")
    if kind == Kind.ONCE:
        timestamp = parse_timestamp(at)
        if isinstance(timestamp, InputError) or timestamp.tzinfo is not None:
            return InputError("once jobs require an ISO 8601 timestamp without an offset")
        return Once(timestamp)
    if kind not in (Kind.DAILY, Kind.WEEKLY):
        return InputError("when.kind must be daily, weekly, or once")
    if not isinstance(at, str) or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", at):
        return InputError("daily and weekly jobs require a time in HH:MM format")
    wall_time = time.fromisoformat(at)
    if kind == Kind.DAILY:
        return Daily(wall_time)

    days = raw.get("days")
    if not isinstance(days, list) or any(
        not isinstance(day, str) or day.upper() not in Weekday.__members__ for day in days
    ):
        return InputError("weekly jobs require a list of three-letter weekday names")
    return Weekly(wall_time, frozenset(Weekday[day.upper()] for day in days))


def parse_job(raw: object) -> Job | DisabledJob | InputError:
    if not isinstance(raw, dict) or not isinstance(job_id := raw.get("id"), str):
        return InputError("each job must be a mapping with a string id")
    enabled = raw.get("enabled", True)
    if not isinstance(enabled, bool):
        return InputError("enabled must be true or false")
    trigger = parse_trigger(raw.get("when"))
    if isinstance(trigger, InputError):
        return trigger

    source_uri = raw.get("source")
    if not isinstance(source_uri, str) or not source_uri.startswith("mount://"):
        return InputError("source must begin with mount://")
    source = PurePosixPath(source_uri.removeprefix("mount://"))
    if source.is_absolute() or "\x00" in source_uri:
        return InputError("source must be a relative path within the mount")

    patterns = raw.get("exclude", [])
    if not isinstance(patterns, list) or any(not isinstance(pattern, str) for pattern in patterns):
        return InputError("exclude must be a list of strings")
    tags = raw.get("tags", [])
    if not isinstance(tags, list) or any(not isinstance(tag, str) for tag in tags):
        return InputError("tags must be a list of strings")

    if not enabled:
        return DisabledJob(job_id)
    return Job(job_id, trigger, source, tuple(map(compile_exclusion, patterns)))


def parse_schedule(document: str) -> Schedule | InputError:
    try:
        raw = yaml.load(document, Loader=ScheduleLoader)
    except (yaml.YAMLError, ValueError) as error:
        return InputError(f"invalid YAML schedule: {error}")

    if not isinstance(raw, dict) or type(raw.get("version")) is not int or raw["version"] != 1:
        return InputError("schedule version must be 1")
    zone_name = raw.get("timezone", "UTC")
    if not isinstance(zone_name, str):
        return InputError("timezone must be an IANA timezone name")
    try:
        zone = ZoneInfo(zone_name)
    except (ZoneInfoNotFoundError, ValueError):
        return InputError(f"unknown timezone: {zone_name}")

    if not isinstance(raw.get("jobs"), list):
        return InputError("jobs must be a list")
    jobs = tuple(map(parse_job, raw["jobs"]))
    for index, job in enumerate(jobs, start=1):
        if isinstance(job, InputError):
            return InputError(f"job {index}: {job.message}")
    return Schedule(zone, tuple(job for job in jobs if isinstance(job, (Job, DisabledJob))))


def wall_times(trigger: Trigger, window: Window) -> Iterator[datetime]:
    if isinstance(trigger, Once):
        yield trigger.at
        return

    # A timezone offset can place a local date on either side of its UTC date.
    first = max(date.min.toordinal(), window.start.date().toordinal() - 1)
    last = min(date.max.toordinal(), window.end.date().toordinal() + 1)
    for ordinal in range(first, last + 1):
        day = date.fromordinal(ordinal)
        if isinstance(trigger, Daily) or Weekday(day.weekday()) in trigger.days:
            yield datetime.combine(day, trigger.at)


def trigger_instants(wall_time: datetime, zone: ZoneInfo) -> tuple[datetime, ...]:
    def valid_instant(fold: int) -> Iterator[datetime]:
        local = wall_time.replace(tzinfo=zone, fold=fold)
        try:
            instant = local.astimezone(UTC)
            if instant.astimezone(zone).replace(tzinfo=None) == wall_time:
                yield instant
        except OverflowError:
            return

    # Round-tripping skips nonexistent local times and preserves both sides of a fold.
    return tuple(sorted(frozenset(instant for fold in (0, 1) for instant in valid_instant(fold))))


def due_occurrences(schedule: Schedule, window: Window) -> Iterator[Occurrence]:
    jobs = sorted((job for job in schedule.jobs if isinstance(job, Job)), key=lambda job: job.id)
    for job in jobs:
        for wall_time in wall_times(job.trigger, window):
            for instant in trigger_instants(wall_time, schedule.timezone):
                if window.start <= instant <= window.end:
                    yield Occurrence(job, instant.astimezone(schedule.timezone))


def opening_events(occurrence: Occurrence) -> tuple[JobEligible, JobStarted]:
    job = occurrence.job
    local = occurrence.local_time
    timestamp = local.isoformat(timespec="seconds")
    if local.utcoffset() == timedelta(0):
        timestamp = timestamp.removesuffix("+00:00") + "Z"
    return JobEligible(job.id, job.trigger.kind, timestamp), JobStarted(job.id, len(job.exclusions))


def file_event(job: Job, path: PurePosixPath) -> FileSelected | FileExcluded:
    relative_path = path.as_posix()
    match = next((rule for rule in job.exclusions if rule.matcher.fullmatch(relative_path)), None)
    if match is not None:
        return FileExcluded(job.id, relative_path, match.pattern)
    return FileSelected(job.id, relative_path)


def backup_events(job: Job, files: tuple[PurePosixPath, ...]) -> tuple[Event, ...]:
    ordered_paths = sorted(files, key=PurePosixPath.as_posix)
    events = tuple(file_event(job, path) for path in ordered_paths)
    excluded = sum(isinstance(event, FileExcluded) for event in events)
    return (*events, JobCompleted(job.id, len(events) - excluded, excluded))


def list_files(mount: Path, source: PurePosixPath) -> tuple[PurePosixPath, ...]:
    def raise_walk_error(error: OSError) -> None:
        raise error

    root = mount.resolve(strict=True)
    directory = root.joinpath(*source.parts).resolve(strict=True)
    if not directory.is_relative_to(root):
        raise OSError(f"source resolves outside the mount: {source}")
    return tuple(
        PurePosixPath(file.relative_to(directory).as_posix())
        for folder, _, names in os.walk(directory, onerror=raise_walk_error)
        for name in names
        if (file := Path(folder, name)).is_file()
    )


def write_events(events: Iterable[Event]) -> None:
    for event in events:
        print(json.dumps({"event": event.event, **asdict(event)}, separators=(",", ":")))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--schedule", type=Path, required=True)
    parser.add_argument("--now", required=True)
    parser.add_argument("--duration", default="24")
    parser.add_argument("--mount", type=Path, required=True)
    args = parser.parse_args()

    window = parse_window(args.now, args.duration)
    if isinstance(window, InputError):
        parser.error(window.message)
    try:
        document = args.schedule.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError) as error:
        parser.error(str(error))
    schedule = parse_schedule(document)
    if isinstance(schedule, InputError):
        parser.error(schedule.message)

    write_events((ScheduleParsed(schedule.timezone.key, len(schedule.jobs)),))
    try:
        for occurrence in due_occurrences(schedule, window):
            write_events(opening_events(occurrence))
            files = list_files(args.mount, occurrence.job.source)
            write_events(backup_events(occurrence.job, files))
    except (OSError, RuntimeError) as error:
        print(f"backup_scheduler: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
