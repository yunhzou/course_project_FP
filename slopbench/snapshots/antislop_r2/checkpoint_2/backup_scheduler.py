"""Run a YAML backup schedule and emit JSON Lines."""

import argparse
import json
from collections.abc import Iterator
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path

from backup_files import classify_files, source_directory
from backup_schedule import Job, due_jobs, load_schedule
from backup_strategies import run_strategy


def emit(event: str, **fields: str | int) -> None:
    print(json.dumps({"event": event, **fields}, separators=(",", ":")))


def run_job(job: Job, mount: Path, timestamp: str) -> None:
    report = partial(emit, job_id=job.id)
    report("JOB_STARTED", exclude_count=len(job.exclude))
    selected = excluded = 0

    def selected_paths() -> Iterator[str]:
        nonlocal selected, excluded
        for path, pattern in classify_files(mount, job.source, job.exclude):
            if pattern is None:
                report("FILE_SELECTED", path=path)
                selected += 1
                yield path
            else:
                report("FILE_EXCLUDED", path=path, pattern=pattern)
                excluded += 1

    totals = {}
    if job.strategy is None:
        for _ in selected_paths():
            pass
    else:
        report("STRATEGY_SELECTED", kind=job.strategy.kind)
        totals = run_strategy(
            job.strategy, source_directory(mount, job.source), selected_paths(), timestamp, report
        )
    report("JOB_COMPLETED", selected=selected, excluded=excluded, **totals)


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
        run_job(job, args.mount, now_local)


if __name__ == "__main__":
    main()
