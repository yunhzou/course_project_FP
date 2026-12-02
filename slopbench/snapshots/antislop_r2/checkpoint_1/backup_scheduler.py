"""Simulate a single run of a YAML backup schedule and emit JSON Lines."""

import argparse
import json
from datetime import datetime, timedelta
from pathlib import Path

from backup_files import classify_files
from backup_schedule import Job, due_jobs, load_schedule


def emit(event: str, **fields: str | int) -> None:
    print(json.dumps({"event": event, **fields}, separators=(",", ":")))


def run_job(job: Job, mount: Path) -> None:
    emit("JOB_STARTED", job_id=job.id, exclude_count=len(job.exclude))
    selected = excluded = 0
    for path, pattern in classify_files(mount, job.source, job.exclude):
        if pattern is None:
            emit("FILE_SELECTED", job_id=job.id, path=path)
            selected += 1
        else:
            emit("FILE_EXCLUDED", job_id=job.id, path=path, pattern=pattern)
            excluded += 1
    emit("JOB_COMPLETED", job_id=job.id, selected=selected, excluded=excluded)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--schedule", required=True, type=Path, help="YAML schedule path")
    parser.add_argument("--now", required=True, type=datetime.fromisoformat, help="ISO-8601 clock")
    parser.add_argument("--duration", default=24, type=float, help="inclusive window in hours")
    parser.add_argument("--mount", required=True, type=Path, help="directory for mount://")
    args = parser.parse_args()

    try:
        duration = timedelta(hours=args.duration)
    except (ValueError, OverflowError):
        parser.error("--duration must be a finite number of hours")
    if args.duration < 0:
        parser.error("--duration must be nonnegative")

    schedule = load_schedule(args.schedule)
    now = args.now.replace(second=0, microsecond=0)
    if now.tzinfo is None:
        now = now.replace(tzinfo=schedule.timezone)
    now_local = now.astimezone(schedule.timezone).isoformat()
    if now_local.endswith("+00:00"):
        now_local = now_local.removesuffix("+00:00") + "Z"

    emit("SCHEDULE_PARSED", timezone=schedule.timezone.key, jobs_total=len(schedule.jobs))
    for job in due_jobs(schedule, now, duration):
        emit("JOB_ELIGIBLE", job_id=job.id, kind=job.kind, now_local=now_local)
        run_job(job, args.mount)


if __name__ == "__main__":
    main()
