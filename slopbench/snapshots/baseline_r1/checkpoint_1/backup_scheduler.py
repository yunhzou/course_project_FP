import argparse
import fnmatch
import json
import re
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml


UTC = timezone.utc
WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
GLOB_TOKENS = re.compile(r"(?<![^/])\*\*/|\*\*|\*|\?|\[!?\]?[^\]]*\]|.", re.DOTALL)
GLOB_REGEX = {"**/": "(?:[^/]+/)*", "**": ".*", "*": "[^/]*", "?": "[^/]"}


class ScheduleLoader(yaml.SafeLoader):
    def resolve(self, kind, value, implicit):
        # PyYAML otherwise interprets some unquoted HH:MM values as integers.
        if kind is yaml.ScalarNode and re.fullmatch(r"[0-9]{2}:[0-9]{2}", value):
            return "tag:yaml.org,2002:str"
        return super().resolve(kind, value, implicit)


def emit(event, **fields):
    print(json.dumps({"event": event, **fields}, separators=(",", ":")))


def compile_glob(pattern):
    parts = []
    for token in GLOB_TOKENS.findall(pattern):
        if token in GLOB_REGEX:
            parts.append(GLOB_REGEX[token])
        elif len(token) > 1 and token.startswith("["):
            # Reuse fnmatch's character-class syntax, without its end anchor.
            character_class = fnmatch.translate(token)[:-2]
            parts.append("(?!/)" + character_class)
        else:
            parts.append(re.escape(token))
    return re.compile("".join(parts), re.DOTALL)


def trigger_in_window(local_trigger, zone, start, end):
    for fold in (0, 1):
        instant = local_trigger.replace(tzinfo=zone, fold=fold).astimezone(UTC)
        if start <= instant <= end:
            # A nonexistent clock time will round-trip to a different time.
            if instant.astimezone(zone).replace(tzinfo=None) == local_trigger:
                return True
    return False


def job_is_due(when, zone, start, end):
    kind = when["kind"]
    if kind == "once":
        trigger = datetime.fromisoformat(str(when["at"]))
        if trigger.tzinfo is not None:
            raise ValueError("A once trigger must use a timestamp without a timezone")
        return trigger_in_window(trigger.replace(second=0, microsecond=0), zone, start, end)

    trigger_time = time.fromisoformat(when["at"])
    if kind == "daily":
        days = WEEKDAYS
    elif kind == "weekly":
        days = {day.lower() for day in when["days"]}
    else:
        raise ValueError(f"Unknown schedule kind {kind!r}")
    if not days:
        return False

    # Local dates can fall on either side of their corresponding UTC dates.
    first_day = max(date.min.toordinal(), start.toordinal() - 1)
    last_day = min(date.max.toordinal(), end.toordinal() + 1)
    for ordinal in range(first_day, last_day + 1):
        day = date.fromordinal(ordinal)
        if WEEKDAYS[day.weekday()] in days:
            if trigger_in_window(datetime.combine(day, trigger_time), zone, start, end):
                return True
    return False


def run_job(job, mount):
    job_id = job["id"]
    source_uri = job["source"]
    if not source_uri.startswith("mount://"):
        raise ValueError(f"Job {job_id!r} must use a mount:// source")
    source = (mount / source_uri.removeprefix("mount://").lstrip("/")).resolve()
    if not source.is_relative_to(mount):
        raise ValueError(f"Job {job_id!r} source is outside the mount")

    patterns = [(rule, compile_glob(rule)) for rule in job.get("exclude", [])]
    emit("JOB_STARTED", job_id=job_id, exclude_count=len(patterns))
    paths = sorted(
        path.relative_to(source).as_posix() for path in source.rglob("*") if path.is_file()
    )
    selected = excluded = 0
    for path in paths:
        for rule, matcher in patterns:
            if matcher.fullmatch(path):
                emit("FILE_EXCLUDED", job_id=job_id, path=path, pattern=rule)
                excluded += 1
                break
        else:
            emit("FILE_SELECTED", job_id=job_id, path=path)
            selected += 1
    emit("JOB_COMPLETED", job_id=job_id, selected=selected, excluded=excluded)


def main():
    parser = argparse.ArgumentParser(description="Simulate scheduled backup jobs.")
    parser.add_argument("--schedule", type=Path, required=True)
    parser.add_argument("--now", required=True)
    parser.add_argument("--duration", type=float, default=24)
    parser.add_argument("--mount", type=Path, required=True)
    args = parser.parse_args()

    try:
        with args.schedule.open(encoding="utf-8") as schedule_file:
            schedule = yaml.load(schedule_file, Loader=ScheduleLoader)
        timezone_name = schedule.get("timezone", "UTC")
        zone = ZoneInfo(timezone_name)
        jobs = schedule["jobs"]
        now_text = args.now[:-1] + "+00:00" if args.now.endswith(("Z", "z")) else args.now
        now = datetime.fromisoformat(now_text)
        if now.tzinfo is None:
            now = now.replace(tzinfo=zone)
        start = now.replace(second=0, microsecond=0).astimezone(UTC)
        if args.duration < 0:
            raise ValueError("--duration must be nonnegative")
        end = start + timedelta(hours=args.duration)
        now_local = start.astimezone(zone).isoformat()
        mount = args.mount.resolve()

        emit("SCHEDULE_PARSED", timezone=timezone_name, jobs_total=len(jobs))
        due_jobs = (
            job for job in jobs
            if job.get("enabled", True) and job_is_due(job["when"], zone, start, end)
        )
        for job in sorted(due_jobs, key=lambda job: job["id"]):
            emit("JOB_ELIGIBLE", job_id=job["id"], kind=job["when"]["kind"], now_local=now_local)
            run_job(job, mount)
    except (OSError, ValueError, OverflowError, ZoneInfoNotFoundError, yaml.YAMLError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
