"""Simulate scheduled backups and write their event history to stdout."""

import argparse
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
import json
import os
from pathlib import Path
import re
from zoneinfo import ZoneInfo

from ruamel.yaml import YAML, YAMLError


WEEKDAYS = {
    day: index
    for index, day in enumerate(("mon", "tue", "wed", "thu", "fri", "sat", "sun"))
}


def emit(event, **fields):
    print(json.dumps({"event": event, **fields}, separators=(",", ":")))


def parse_duration(value):
    try:
        hours = Decimal(value)
    except InvalidOperation:
        raise argparse.ArgumentTypeError("duration must be a number of hours") from None
    if not hours.is_finite() or hours < 0:
        raise argparse.ArgumentTypeError("duration must be finite and nonnegative")
    # Trigger instants have whole-second precision, so round the bound down.
    numerator, denominator = hours.as_integer_ratio()
    try:
        return timedelta(seconds=numerator * 3600 // denominator)
    except OverflowError:
        raise argparse.ArgumentTypeError("duration is too large") from None


def within_window(local_time, zone, start, end):
    for fold in (0, 1):
        instant = local_time.replace(tzinfo=zone, fold=fold).astimezone(timezone.utc)
        # A local time in a daylight-saving gap cannot round-trip through UTC.
        if start <= instant <= end and instant.astimezone(zone).replace(tzinfo=None) == local_time:
            return True
    return False


def is_due(when, zone, start, end):
    kind = when["kind"]
    at = when["at"]
    if kind == "once":
        local_time = at if isinstance(at, datetime) else datetime.fromisoformat(at)
        if local_time.tzinfo is not None:
            raise ValueError("a once trigger must be a timestamp without a timezone")
        return within_window(local_time.replace(second=0, microsecond=0), zone, start, end)

    if kind not in ("daily", "weekly"):
        raise ValueError(f"unknown schedule kind {kind!r}")
    at_time = time.fromisoformat(at).replace(second=0, microsecond=0)
    if at_time.tzinfo is not None:
        raise ValueError("a recurring trigger must be a time without a timezone")
    days = None
    if kind == "weekly":
        days = {WEEKDAYS[day.lower()] for day in when["days"]}
        if not days:
            return False

    # A UTC offset is less than one day. Padding covers all possible local dates,
    # even when a clock transition moves the local date backward.
    first_day = max(date.min.toordinal(), start.date().toordinal() - 1)
    last_day = min(date.max.toordinal(), end.date().toordinal() + 1)
    for ordinal in range(first_day, last_day + 1):
        day = date.fromordinal(ordinal)
        if days is None or day.weekday() in days:
            if within_window(datetime.combine(day, at_time), zone, start, end):
                return True
    return False


def compile_glob(pattern):
    """Compile a case-sensitive glob against an entire POSIX relative path."""
    parts = []
    index = 0
    while index < len(pattern):
        char = pattern[index]
        if char == "*":
            start = index
            while index < len(pattern) and pattern[index] == "*":
                index += 1
            if index - start == 1:
                parts.append("[^/]*")
            elif (start == 0 or pattern[start - 1] == "/") and pattern[index:index + 1] == "/":
                parts.append("(?:[^/]+/)*")
                index += 1
            else:
                parts.append(".*")
            continue
        if char == "?":
            parts.append("[^/]")
        elif char == "[":
            first = index + 1
            negated = pattern[first:first + 1] == "!"
            if negated:
                first += 1
            # An initial ']' in the class is itself a member of the class.
            end = pattern.find("]", first + (pattern[first:first + 1] == "]"))
            if end == -1:
                parts.append(r"\[")
            else:
                members = re.escape(pattern[first:end]).replace(r"\-", "-")
                character_class = "[" + ("^" if negated else "") + members + "]"
                try:
                    re.compile(character_class)
                except re.error:
                    parts.append("[^/]" if negated else "(?!)")
                else:
                    parts.append("(?!/)" + character_class)
                index = end
        else:
            parts.append(re.escape(char))
        index += 1
    return re.compile("".join(parts), re.DOTALL)


def iter_files(source):
    def raise_walk_error(error):
        raise error

    for directory, _, filenames in os.walk(source, onerror=raise_walk_error):
        for name in filenames:
            path = Path(directory) / name
            if path.is_file():
                yield path.relative_to(source).as_posix()


def run_job(job, mount):
    job_id = job["id"]
    uri = job["source"]
    if not uri.startswith("mount://"):
        raise ValueError(f"invalid source for {job_id!r}: {uri!r}")
    source = (mount / uri[len("mount://"):].lstrip("/")).resolve()
    if not source.is_relative_to(mount):
        raise ValueError(f"source for {job_id!r} is outside the mount")

    rules = [(pattern, compile_glob(pattern)) for pattern in job.get("exclude", [])]
    emit("JOB_STARTED", job_id=job_id, exclude_count=len(rules))
    selected = excluded = 0
    for path in sorted(iter_files(source)):
        pattern = next((pattern for pattern, glob in rules if glob.fullmatch(path)), None)
        if pattern is None:
            emit("FILE_SELECTED", job_id=job_id, path=path)
            selected += 1
        else:
            emit("FILE_EXCLUDED", job_id=job_id, path=path, pattern=pattern)
            excluded += 1
    emit("JOB_COMPLETED", job_id=job_id, selected=selected, excluded=excluded)


def run(schedule_path, now, duration, mount):
    with schedule_path.open(encoding="utf-8") as stream:
        schedule = YAML(typ="safe").load(stream)
    if schedule["version"] != 1:
        raise ValueError("unsupported schedule version")
    timezone_name = schedule.get("timezone", "UTC")
    zone = ZoneInfo(timezone_name)
    jobs = schedule["jobs"]

    now = datetime.fromisoformat(now)
    if now.tzinfo is None:
        raise ValueError("--now must include a UTC offset")
    start = now.astimezone(timezone.utc).replace(second=0, microsecond=0)
    end = start + duration
    now_local = start.astimezone(zone).isoformat()
    if now_local.endswith("+00:00"):
        now_local = now_local[:-6] + "Z"
    emit("SCHEDULE_PARSED", timezone=timezone_name, jobs_total=len(jobs))

    due_jobs = (
        job for job in jobs
        if job.get("enabled", True) and is_due(job["when"], zone, start, end)
    )
    for job in sorted(due_jobs, key=lambda job: job["id"]):
        emit("JOB_ELIGIBLE", job_id=job["id"], kind=job["when"]["kind"], now_local=now_local)
        run_job(job, mount)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--schedule", required=True, type=Path, help="YAML schedule file")
    parser.add_argument("--now", required=True, help="ISO 8601 time with a UTC offset")
    parser.add_argument("--duration", type=parse_duration, default="24", help="hours to simulate")
    parser.add_argument("--mount", required=True, type=Path, help="mount:// root directory")
    args = parser.parse_args()
    try:
        run(args.schedule, args.now, args.duration, args.mount.resolve())
    except (KeyError, OSError, OverflowError, TypeError, ValueError, YAMLError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
