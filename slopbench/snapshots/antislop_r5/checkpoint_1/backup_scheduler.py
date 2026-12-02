"""Simulate scheduled backups and write compact JSON Lines to stdout."""

import argparse
import json
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path

from backup_files import compile_glob, source_files
from backup_schedule import Job, load_schedule


def emit(event: str, **fields: object) -> None:
    print(json.dumps({"event": event, **fields}, separators=(",", ":")))


def run_job(job: Job, mount: Path) -> None:
    rules = [(pattern, compile_glob(pattern)) for pattern in job.exclude]
    emit("JOB_STARTED", job_id=job.id, exclude_count=len(rules))
    selected = excluded = 0
    for path in source_files(mount, job.source):
        match = next((pattern for pattern, glob in rules if glob.fullmatch(path)), None)
        if match is None:
            selected += 1
            emit("FILE_SELECTED", job_id=job.id, path=path)
        else:
            excluded += 1
            emit("FILE_EXCLUDED", job_id=job.id, path=path, pattern=match)
    emit("JOB_COMPLETED", job_id=job.id, selected=selected, excluded=excluded)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--schedule", required=True, type=Path, help="YAML schedule path")
    parser.add_argument(
        "--now", required=True, type=datetime.fromisoformat,
        help="ISO 8601 start of the scheduling window",
    )
    parser.add_argument(
        "--duration", type=float, default=24, help="inclusive window in hours (default: 24)"
    )
    parser.add_argument("--mount", required=True, type=Path, help="directory at mount://")
    args = parser.parse_args()

    if not math.isfinite(args.duration) or args.duration < 0:
        parser.error("--duration must be a finite, non-negative number of hours")
    schedule = load_schedule(args.schedule)
    now = args.now
    if now.tzinfo is None:
        now = now.replace(tzinfo=schedule.zone)
    start = now.replace(second=0, microsecond=0).astimezone(timezone.utc)
    end = (start + timedelta(hours=args.duration)).replace(second=0, microsecond=0)
    now_local = start.astimezone(schedule.zone).isoformat(timespec="seconds")
    if now_local.endswith("+00:00"):
        now_local = now_local.removesuffix("+00:00") + "Z"

    mount = args.mount.resolve()
    emit("SCHEDULE_PARSED", timezone=schedule.zone.key, jobs_total=len(schedule.jobs))
    for job in sorted(schedule.jobs, key=lambda job: job.id):
        if job.enabled and job.trigger.is_due(schedule.zone, start, end):
            emit("JOB_ELIGIBLE", job_id=job.id, kind=job.trigger.kind, now_local=now_local)
            run_job(job, mount)


if __name__ == "__main__":
    main()
