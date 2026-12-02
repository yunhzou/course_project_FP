"""Run a simulated backup schedule and write compact JSON Lines to stdout."""

import argparse
import json
import sys
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path

from ruamel.yaml.error import YAMLError

from backup_files import compile_glob, relative_files, source_directory
from backup_schedule import Job, load_schedule
from backup_strategies import PackWriter, file_details


_INDIVIDUAL_EVENTS = {"full": "FILE_BACKED_UP", "verify": "FILE_VERIFIED"}


def emit(event: str, **fields: object) -> None:
    print(json.dumps({"event": event, **fields}, separators=(",", ":")))


def run_job(job: Job, mount: Path, timestamp: str) -> None:
    """Report file selection and execute the configured strategy at the simulation time."""
    rules = [(pattern, compile_glob(pattern)) for pattern in job.exclude]
    emit_job = partial(emit, job_id=job.id)
    emit_job("JOB_STARTED", exclude_count=len(rules))

    strategy = job.strategy
    pack = None
    individual_event = None
    if strategy is not None:
        emit_job("STRATEGY_SELECTED", kind=strategy.kind)
        individual_event = _INDIVIDUAL_EVENTS.get(strategy.kind)
        if strategy.kind == "pack":
            pack = PackWriter(strategy.max_pack_bytes, timestamp, emit_job)

    selected = excluded = total_size = 0
    directory = source_directory(mount, job.source)
    for path in relative_files(directory):
        match = next((pattern for pattern, regex in rules if regex.fullmatch(path)), None)
        if match is not None:
            excluded += 1
            emit_job("FILE_EXCLUDED", path=path, pattern=match)
            continue

        selected += 1
        emit_job("FILE_SELECTED", path=path)
        if pack is not None:
            pack.add(directory / path, path)
        elif individual_event is not None:
            size, checksum = file_details(directory / path)
            total_size += size
            emit_job(individual_event, path=path, size=size, checksum=checksum)

    summary = {"selected": selected, "excluded": excluded}
    if pack is not None:
        pack.finish()
        summary.update(packs=pack.packs, total_size=pack.total_size)
    elif individual_event is not None:
        summary["total_size"] = total_size
    emit_job("JOB_COMPLETED", **summary)


def simulate(schedule_path: Path, now: str, duration: float, mount: Path) -> None:
    """Evaluate the simulation window and run its eligible jobs in ID order."""
    timestamp = datetime.fromisoformat(now)
    if timestamp.tzinfo is None:
        raise ValueError("--now must include a UTC offset")
    if duration < 0:
        raise ValueError("--duration must be nonnegative")

    start = timestamp.astimezone(UTC).replace(second=0, microsecond=0)
    end = (start + timedelta(hours=duration)).replace(second=0, microsecond=0)
    timezone, jobs = load_schedule(schedule_path)
    emit("SCHEDULE_PARSED", timezone=timezone.key, jobs_total=len(jobs))

    now_local = start.astimezone(timezone).isoformat()
    if now_local.endswith("+00:00"):
        now_local = now_local.removesuffix("+00:00") + "Z"
    mount = mount.resolve()
    for job in sorted(jobs, key=lambda job: job.id):
        if job.is_due(timezone, start, end):
            emit("JOB_ELIGIBLE", job_id=job.id, kind=job.kind, now_local=now_local)
            run_job(job, mount, now_local)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--schedule", required=True, type=Path, help="YAML schedule path")
    parser.add_argument("--now", required=True, help="ISO 8601 timestamp with UTC offset")
    parser.add_argument("--duration", type=float, default=24, help="Window in hours (default: 24)")
    parser.add_argument("--mount", required=True, type=Path, help="Root directory for mount://")
    args = parser.parse_args()

    try:
        simulate(args.schedule, args.now, args.duration, args.mount)
    except (OSError, YAMLError, KeyError, TypeError, ValueError, OverflowError) as error:
        print(f"{parser.prog}: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
