"""Simulate jobs from a YAML backup schedule and emit JSON Lines events."""

import argparse
import json
import re
from datetime import date, datetime, time, timedelta, timezone
from fnmatch import translate as translate_fnmatch
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml


UTC = timezone.utc
WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
GLOB_TOKENS = re.compile(r"\*{2,}/?|\*|\?|\[!?\]?[^]]*\]|.", re.DOTALL)


def emit(event, **fields):
    print(json.dumps({"event": event, **fields}, separators=(",", ":")))


def in_window(local_trigger, zone, start, end):
    # Check both folds so a repeated local time can match either occurrence.
    for fold in (0, 1):
        trigger = local_trigger.replace(tzinfo=zone, fold=fold).astimezone(UTC)
        if start <= trigger <= end:
            # A local time in a daylight saving gap will not round-trip.
            if trigger.astimezone(zone).replace(tzinfo=None) == local_trigger:
                return True
    return False


def is_due(when, zone, start, end):
    kind = when["kind"]
    if kind == "once":
        local_trigger = datetime.fromisoformat(when["at"]).replace(second=0, microsecond=0)
        if local_trigger.tzinfo is not None:
            raise ValueError("a once trigger must be a local timestamp without a UTC offset")
        return in_window(local_trigger, zone, start, end)

    if kind not in ("daily", "weekly"):
        raise ValueError(f"unknown schedule kind {kind!r}")
    trigger_time = time.fromisoformat(when["at"]).replace(second=0, microsecond=0)
    days = {WEEKDAYS.index(day.lower()) for day in when["days"]} if kind == "weekly" else range(7)

    # A local date can differ from its UTC date by at most one day.
    first_day = max(date.min.toordinal(), start.date().toordinal() - 1)
    last_day = min(date.max.toordinal(), end.date().toordinal() + 1)
    for day in range(first_day, last_day + 1):
        local_date = date.fromordinal(day)
        if local_date.weekday() in days:
            local_trigger = datetime.combine(local_date, trigger_time)
            if in_window(local_trigger, zone, start, end):
                return True
    return False


def compile_glob(pattern):
    regex = []
    for match in GLOB_TOKENS.finditer(pattern):
        token = match.group()
        if token == "*":
            regex.append("[^/]*")
        elif token == "?":
            regex.append("[^/]")
        elif token.startswith("**"):
            if token.endswith("/"):
                at_segment_start = match.start() == 0 or pattern[match.start() - 1] == "/"
                regex.append("(?:.*/)?" if at_segment_start else ".*/")
            else:
                regex.append(".*")
        elif token.startswith("[") and len(token) > 1:
            # Reuse shell-style character classes, but keep them within a path segment.
            char_class = translate_fnmatch(token).removesuffix(r"\Z").removesuffix(r"\z")
            regex.append("(?!/)" + char_class)
        else:
            regex.append(re.escape(token))
    return re.compile("".join(regex), re.DOTALL)


def run_job(job, mount):
    job_id = job["id"]
    prefix = "mount://"
    if not job["source"].startswith(prefix):
        raise ValueError(f"job {job_id!r} must use a mount:// source")
    source = (mount / job["source"].removeprefix(prefix)).resolve()
    if not source.is_relative_to(mount):
        raise ValueError(f"source for job {job_id!r} must be within the mount")

    patterns = [(pattern, compile_glob(pattern)) for pattern in job.get("exclude", [])]
    emit("JOB_STARTED", job_id=job_id, exclude_count=len(patterns))
    paths = sorted(path.relative_to(source).as_posix() for path in source.rglob("*") if path.is_file())
    selected = excluded = 0
    for path in paths:
        for pattern, compiled in patterns:
            if compiled.fullmatch(path):
                emit("FILE_EXCLUDED", job_id=job_id, path=path, pattern=pattern)
                excluded += 1
                break
        else:
            emit("FILE_SELECTED", job_id=job_id, path=path)
            selected += 1

    emit("JOB_COMPLETED", job_id=job_id, selected=selected, excluded=excluded)


def run_schedule(args):
    with args.schedule.open(encoding="utf-8") as schedule_file:
        # Keep YAML scalars as written, including unquoted HH:MM and ISO timestamps.
        schedule = yaml.load(schedule_file, Loader=yaml.BaseLoader)

    zone_name = schedule.get("timezone", "UTC")
    zone = ZoneInfo(zone_name)
    jobs = schedule["jobs"]

    now_text = args.now[:-1] + "+00:00" if args.now.endswith("Z") else args.now
    now = datetime.fromisoformat(now_text).replace(second=0, microsecond=0)
    if now.tzinfo is None:
        now = now.replace(tzinfo=zone)
    start = now.astimezone(UTC)
    if args.duration < 0:
        raise ValueError("duration must be nonnegative")
    end = start + timedelta(hours=args.duration)
    now_local = start.astimezone(zone).isoformat(timespec="seconds")
    if now_local.endswith("+00:00"):
        now_local = now_local.removesuffix("+00:00") + "Z"

    emit("SCHEDULE_PARSED", timezone=zone_name, jobs_total=len(jobs))
    mount = args.mount.resolve()
    for job in sorted(jobs, key=lambda job: job["id"]):
        if job.get("enabled", "true").lower() == "false":
            continue
        when = job["when"]
        if is_due(when, zone, start, end):
            emit("JOB_ELIGIBLE", job_id=job["id"], kind=when["kind"], now_local=now_local)
            run_job(job, mount)


def main():
    parser = argparse.ArgumentParser(description="Simulate scheduled backups and emit JSON Lines events.")
    parser.add_argument("--schedule", required=True, type=Path)
    parser.add_argument("--now", required=True)
    parser.add_argument("--duration", type=float, default=24, help="Simulation window in hours")
    parser.add_argument("--mount", required=True, type=Path)
    try:
        run_schedule(parser.parse_args())
    except (KeyError, OSError, OverflowError, ValueError, yaml.YAMLError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
