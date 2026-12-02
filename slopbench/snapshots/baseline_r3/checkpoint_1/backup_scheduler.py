import argparse
import fnmatch
import json
import os
import re
from datetime import date, datetime, time, timedelta, timezone
from fractions import Fraction
from pathlib import Path
from zoneinfo import ZoneInfo

from ruamel.yaml import YAML


WEEKDAYS = {name: index for index, name in enumerate(
    ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
)}
GLOB_TOKENS = re.compile(r"(?<![^/])\*{2,}/|\*+|\?|\[!?]?[^\]]*\]|.", re.DOTALL)


def emit(event, **fields):
    print(json.dumps({"event": event, **fields}, separators=(",", ":")))


def trigger_in_window(local_time, zone, start, end):
    # A repeated local minute can have two UTC instants. A skipped one has none.
    for fold in (0, 1):
        instant = local_time.replace(tzinfo=zone, fold=fold).astimezone(timezone.utc)
        if start <= instant <= end and instant.astimezone(zone).replace(tzinfo=None) == local_time:
            return True
    return False


def is_due(when, zone, start, end):
    kind = when["kind"]
    at = when["at"]
    if kind == "once":
        local_time = at if isinstance(at, datetime) else datetime.fromisoformat(at)
        return trigger_in_window(local_time.replace(second=0, microsecond=0), zone, start, end)

    at = time.fromisoformat(at).replace(second=0, microsecond=0)
    weekdays = {WEEKDAYS[day.lower()] for day in when["days"]} if kind == "weekly" else range(7)
    # Local dates can be a day ahead of or behind the corresponding UTC date.
    first_day = max(date.min.toordinal(), start.date().toordinal() - 1)
    last_day = min(date.max.toordinal(), end.date().toordinal() + 1)
    for ordinal in range(first_day, last_day + 1):
        day = date.fromordinal(ordinal)
        if day.weekday() in weekdays and trigger_in_window(datetime.combine(day, at), zone, start, end):
            return True
    return False


def compile_glob(pattern):
    parts = []
    for match in GLOB_TOKENS.finditer(pattern):
        token = match[0]
        if token == "*":
            parts.append("[^/]*")
        elif token.startswith("*"):
            parts.append("(?:[^/]+/)*" if token.endswith("/") else ".*")
        elif token == "?":
            parts.append("[^/]")
        elif len(token) > 1 and token.startswith("["):
            # Reuse fnmatch's character class syntax without its end anchor.
            character_class = fnmatch.translate(token)[:-2]
            parts.append(f"(?!/){character_class}")
        else:
            parts.append(re.escape(token))
    return re.compile("".join(parts), re.DOTALL)


def run_job(job, mount):
    job_id = job["id"]
    scheme, separator, source_path = job["source"].partition("://")
    source = (mount / source_path.lstrip("/")).resolve()
    if scheme != "mount" or not separator or not source.is_relative_to(mount):
        raise ValueError(f"Invalid source for job {job_id!r}: {job['source']!r}")

    rules = [(pattern, compile_glob(pattern)) for pattern in job.get("exclude", [])]
    emit("JOB_STARTED", job_id=job_id, exclude_count=len(rules))
    paths = []
    for directory, _, filenames in os.walk(source):
        for filename in filenames:
            path = Path(directory) / filename
            if path.is_file():
                paths.append(path.relative_to(source).as_posix())

    selected = excluded = 0
    for path in sorted(paths):
        for pattern, matcher in rules:
            if matcher.fullmatch(path):
                excluded += 1
                emit("FILE_EXCLUDED", job_id=job_id, path=path, pattern=pattern)
                break
        else:
            selected += 1
            emit("FILE_SELECTED", job_id=job_id, path=path)
    emit("JOB_COMPLETED", job_id=job_id, selected=selected, excluded=excluded)


def main():
    parser = argparse.ArgumentParser(description="Simulate scheduled backups and emit JSON Lines.")
    parser.add_argument("--schedule", type=Path, required=True)
    parser.add_argument("--now", required=True)
    parser.add_argument("--duration", default="24", help="Simulation duration in hours (default: 24)")
    parser.add_argument("--mount", type=Path, required=True)
    args = parser.parse_args()

    with args.schedule.open(encoding="utf-8") as schedule_file:
        schedule = YAML(typ="safe").load(schedule_file)
    zone_name = schedule.get("timezone", "UTC")
    zone = ZoneInfo(zone_name)
    try:
        now_text = args.now
        if now_text.endswith(("Z", "z")):
            now_text = now_text[:-1] + "+00:00"
        now = datetime.fromisoformat(now_text)
        if now.tzinfo is None:
            now = now.replace(tzinfo=zone)
        local_now = now.astimezone(zone).replace(second=0, microsecond=0)
        start = local_now.astimezone(timezone.utc)
        duration = Fraction(args.duration)
        if duration < 0:
            raise ValueError("--duration must be nonnegative")
        end = start + timedelta(microseconds=int(duration * 3_600_000_000))
    except (ValueError, ZeroDivisionError, OverflowError) as error:
        parser.error(str(error))

    jobs = schedule["jobs"]
    mount = args.mount.resolve()
    # ISO date and time use 19 characters, followed by the six-character offset.
    now_local = local_now.isoformat(timespec="seconds")[:25]
    if now_local.endswith("+00:00"):
        now_local = now_local[:-6] + "Z"

    emit("SCHEDULE_PARSED", timezone=zone_name, jobs_total=len(jobs))
    for job in sorted(jobs, key=lambda job: job["id"]):
        if job.get("enabled", True) and is_due(job["when"], zone, start, end):
            emit("JOB_ELIGIBLE", job_id=job["id"], kind=job["when"]["kind"], now_local=now_local)
            run_job(job, mount)


if __name__ == "__main__":
    main()
