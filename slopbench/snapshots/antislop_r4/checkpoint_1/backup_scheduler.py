"""Simulate due backups and write their event history to standard output."""

import argparse
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import yaml

from backup_files import classify_files, source_directory
from schedule import Job, read_schedule


def emit(event: str, **fields: str | int) -> None:
    print(json.dumps({"event": event, **fields}, separators=(",", ":")))


def run_job(job: Job, mount: Path) -> None:
    directory = source_directory(mount, job.source)
    emit("JOB_STARTED", job_id=job.id, exclude_count=len(job.exclude))
    selected = excluded = 0
    for path, pattern in classify_files(directory, job.exclude):
        if pattern is None:
            emit("FILE_SELECTED", job_id=job.id, path=path)
            selected += 1
        else:
            emit("FILE_EXCLUDED", job_id=job.id, path=path, pattern=pattern)
            excluded += 1
    emit("JOB_COMPLETED", job_id=job.id, selected=selected, excluded=excluded)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--schedule", required=True, type=Path, help="YAML schedule file")
    parser.add_argument("--now", required=True, type=datetime.fromisoformat, help="ISO 8601 time")
    parser.add_argument("--duration", default=24, type=float, help="window length in hours")
    parser.add_argument("--mount", required=True, type=Path, help="root of mount:// sources")
    args = parser.parse_args()

    try:
        schedule = read_schedule(args.schedule)
        now = args.now.replace(second=0, microsecond=0)
        if now.tzinfo is None:
            now = now.replace(tzinfo=schedule.timezone)
        start = now.astimezone(UTC)
        if args.duration < 0:
            raise ValueError("--duration must be non-negative")
        end = start + timedelta(hours=args.duration)
        mount = args.mount.resolve()

        emit("SCHEDULE_PARSED", timezone=schedule.timezone.key, jobs_total=len(schedule.jobs))
        now_local = start.astimezone(schedule.timezone).isoformat().replace("+00:00", "Z")
        for job in sorted(schedule.jobs, key=lambda job: job.id):
            if job.is_due(start, end, schedule.timezone):
                emit("JOB_ELIGIBLE", job_id=job.id, kind=job.kind, now_local=now_local)
                run_job(job, mount)
    except (KeyError, OSError, OverflowError, TypeError, ValueError, yaml.YAMLError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
