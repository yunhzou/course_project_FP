"""Simulate scheduled backups and write their event history to stdout."""

import argparse
import json
from datetime import UTC, datetime, timedelta
from functools import partial
from math import isfinite
from pathlib import Path

from backup_files import compile_glob, source_directory, source_files
from backup_strategies import IndividualBackup, PackBackup
from schedule import Job, is_due, read_schedule


def emit(event: str, **fields: object) -> None:
    print(json.dumps({"event": event, **fields}, separators=(",", ":")))


def run_job(job: Job, mount: Path, now_local: str) -> None:
    """Execute one job and emit file decisions in relative path order."""
    emit("JOB_STARTED", job_id=job.id, exclude_count=len(job.exclude))
    backup: IndividualBackup | PackBackup | None = None
    if job.strategy is not None:
        kind = job.strategy.kind
        emit("STRATEGY_SELECTED", job_id=job.id, kind=kind)
        root = source_directory(mount, job.source)
        job_emit = partial(emit, job_id=job.id)
        if kind == "pack":
            backup = PackBackup(root, job.strategy.max_pack_bytes, now_local, job_emit)
        else:
            backup = IndividualBackup(root, kind, job_emit)

    rules = [(pattern, compile_glob(pattern)) for pattern in job.exclude]
    selected = excluded = 0
    for path in source_files(mount, job.source):
        pattern = next((rule for rule, glob in rules if glob.fullmatch(path)), None)
        if pattern is None:
            emit("FILE_SELECTED", job_id=job.id, path=path)
            selected += 1
            if backup is not None:
                backup.process(path)
        else:
            emit("FILE_EXCLUDED", job_id=job.id, path=path, pattern=pattern)
            excluded += 1
    totals = backup.finish() if backup is not None else {}
    emit("JOB_COMPLETED", job_id=job.id, selected=selected, excluded=excluded, **totals)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--schedule", required=True, type=Path, help="YAML schedule path")
    parser.add_argument("--now", required=True, type=datetime.fromisoformat, help="ISO 8601 time")
    parser.add_argument("--duration", default=24, type=float, help="inclusive window in hours")
    parser.add_argument("--mount", required=True, type=Path, help="root directory for mount://")
    args = parser.parse_args()
    if not isfinite(args.duration) or args.duration < 0:
        parser.error("--duration must be a finite, non-negative number of hours")

    schedule = read_schedule(args.schedule)
    start = args.now.replace(second=0, microsecond=0)
    if start.tzinfo is None:
        start = start.replace(tzinfo=schedule.timezone)
    start = start.astimezone(UTC)
    end = start + timedelta(hours=args.duration)
    now_local = start.astimezone(schedule.timezone).isoformat()
    if now_local.endswith("+00:00"):
        now_local = now_local[:-6] + "Z"

    emit("SCHEDULE_PARSED", timezone=schedule.timezone.key, jobs_total=len(schedule.jobs))
    for job in sorted(schedule.jobs, key=lambda job: job.id):
        if is_due(job, schedule.timezone, start, end):
            emit("JOB_ELIGIBLE", job_id=job.id, kind=job.kind, now_local=now_local)
            run_job(job, args.mount, now_local)


if __name__ == "__main__":
    main()
