"""Run scheduled backups and write compact JSON Lines to stdout."""

import argparse
import json
import math
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path

from backup_files import compile_glob, relative_files, source_directory
from backup_schedule import Job, load_schedule
from backup_strategies import PackWriter, backup_directory, process_file


def emit(event: str, **fields: object) -> None:
    print(json.dumps({"event": event, **fields}, separators=(",", ":")))


def run_job(job: Job, mount: Path, timestamp: str | None = None) -> None:
    emit_job = partial(emit, job_id=job.id)
    rules = [(pattern, compile_glob(pattern)) for pattern in job.exclude]
    emit_job("JOB_STARTED", exclude_count=len(rules))
    strategy = job.strategy
    if strategy is not None:
        emit_job("STRATEGY_SELECTED", kind=strategy.kind)

    source = source_directory(mount, job.source)
    paths = relative_files(source)
    selected = excluded = total_size = 0
    summary = {}
    with ExitStack() as stack:
        destination = None
        pack = None
        if strategy is not None and strategy.kind in {"full", "pack"}:
            destination = stack.enter_context(backup_directory(job.destination))
            if strategy.kind == "pack":
                if timestamp is None:
                    timestamp = format_timestamp(datetime.now(timezone.utc))
                pack = PackWriter(destination, strategy.max_pack_bytes, timestamp, emit_job)
                stack.callback(pack.close)

        for path in paths:
            match = next((pattern for pattern, glob in rules if glob.fullmatch(path)), None)
            if match is not None:
                excluded += 1
                emit_job("FILE_EXCLUDED", path=path, pattern=match)
                continue

            selected += 1
            emit_job("FILE_SELECTED", path=path)
            if pack is not None:
                total_size += pack.add(source, path)
            elif strategy is not None:
                total_size += process_file(source, path, destination, emit_job)

        if pack is not None:
            pack.finish_pack()
            summary["packs"] = pack.packs
        if strategy is not None:
            summary["total_size"] = total_size
    emit_job("JOB_COMPLETED", selected=selected, excluded=excluded, **summary)


def format_timestamp(instant: datetime) -> str:
    timestamp = instant.isoformat(timespec="seconds")
    return timestamp.removesuffix("+00:00") + "Z" if timestamp.endswith("+00:00") else timestamp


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
    now_local = format_timestamp(start.astimezone(schedule.zone))

    mount = args.mount.resolve()
    emit("SCHEDULE_PARSED", timezone=schedule.zone.key, jobs_total=len(schedule.jobs))
    for job in sorted(schedule.jobs, key=lambda job: job.id):
        if job.enabled and job.trigger.is_due(schedule.zone, start, end):
            emit("JOB_ELIGIBLE", job_id=job.id, kind=job.trigger.kind, now_local=now_local)
            run_job(job, mount, now_local)


if __name__ == "__main__":
    main()
