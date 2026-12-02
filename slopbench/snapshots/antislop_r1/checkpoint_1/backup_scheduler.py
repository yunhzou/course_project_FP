"""Run a simulated backup schedule and write compact JSON Lines to stdout."""

import argparse
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

from ruamel.yaml.error import YAMLError

from backup_files import compile_glob, source_files
from backup_schedule import Job, load_schedule


def emit(event: str, **fields: object) -> None:
    print(json.dumps({"event": event, **fields}, separators=(",", ":")))


def run_job(job: Job, mount: Path) -> None:
    """Simulate a backup by reporting one event per file and tallying results."""
    rules = [(pattern, compile_glob(pattern)) for pattern in job.exclude]
    emit("JOB_STARTED", job_id=job.id, exclude_count=len(rules))
    selected = excluded = 0
    for path in source_files(mount, job.source):
        match = next((pattern for pattern, regex in rules if regex.fullmatch(path)), None)
        if match is None:
            selected += 1
            emit("FILE_SELECTED", job_id=job.id, path=path)
        else:
            excluded += 1
            emit("FILE_EXCLUDED", job_id=job.id, path=path, pattern=match)
    emit("JOB_COMPLETED", job_id=job.id, selected=selected, excluded=excluded)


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
            run_job(job, mount)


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
