"""Simulate due backups and write their event history to standard output."""

import argparse
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import yaml

from backup_files import classify_files, source_directory
from backup_strategies import PackWriter, backup_file, verify_file
from schedule import Job, read_schedule


FILE_ACTIONS = {
    "full": (backup_file, "FILE_BACKED_UP"),
    "verify": (verify_file, "FILE_VERIFIED"),
}


def emit(event: str, **fields: str | int) -> None:
    print(json.dumps({"event": event, **fields}, separators=(",", ":")))


def run_job(job: Job, mount: Path, timestamp: str) -> None:
    directory = source_directory(mount, job.source)
    emit("JOB_STARTED", job_id=job.id, exclude_count=len(job.exclude))
    strategy = job.strategy
    packer = None
    if strategy is not None:
        emit("STRATEGY_SELECTED", job_id=job.id, kind=strategy.kind)
        if strategy.kind == "pack":
            packer = PackWriter(directory, strategy.max_pack_bytes, timestamp)

    selected = excluded = total_size = 0
    for path, pattern in classify_files(directory, job.exclude):
        if pattern is not None:
            emit("FILE_EXCLUDED", job_id=job.id, path=path, pattern=pattern)
            excluded += 1
            continue

        emit("FILE_SELECTED", job_id=job.id, path=path)
        selected += 1
        if packer is not None:
            for event, fields in packer.add(path):
                emit(event, job_id=job.id, **fields)
        elif strategy is not None:
            process_file, event = FILE_ACTIONS[strategy.kind]
            size, checksum = process_file(directory / path)
            emit(event, job_id=job.id, path=path, size=size, checksum=checksum)
            total_size += size

    summary = {"selected": selected, "excluded": excluded}
    if packer is not None:
        for event, fields in packer.finish():
            emit(event, job_id=job.id, **fields)
        summary["packs"] = packer.count
        total_size = packer.total_size
    if strategy is not None:
        summary["total_size"] = total_size
    emit("JOB_COMPLETED", job_id=job.id, **summary)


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
        timestamp = start.isoformat().replace("+00:00", "Z")
        now_local = start.astimezone(schedule.timezone).isoformat().replace("+00:00", "Z")
        for job in sorted(schedule.jobs, key=lambda job: job.id):
            if job.is_due(start, end, schedule.timezone):
                emit("JOB_ELIGIBLE", job_id=job.id, kind=job.kind, now_local=now_local)
                run_job(job, mount, timestamp)
    except (KeyError, OSError, OverflowError, TypeError, ValueError, yaml.YAMLError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
