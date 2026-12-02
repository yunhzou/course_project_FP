"""Run a backup schedule at a simulated time and write compact JSON Lines."""

import argparse
import json
import sys
import tarfile
from collections.abc import Callable, Collection
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path

from ruamel.yaml.error import YAMLError

from backup_destination import back_up_file, destination_directory, destination_state
from backup_files import compile_glob, file_details, relative_files, source_directory
from backup_schedule import Job, load_schedule
from backup_strategies import PackWriter


_INDIVIDUAL_EVENTS = {"full": "FILE_BACKED_UP", "verify": "FILE_VERIFIED"}


def emit(event: str, **fields: object) -> None:
    print(json.dumps({"event": event, **fields}, separators=(",", ":")))


def process_individual_file(
    source: Path, path: str, previous_hash: str | None, destination: Path | None,
    event: str | None, emit_job: Callable[..., None],
) -> tuple[int, bool]:
    """Process an individual file and return its processed size and skip status."""
    details = file_details(source) if previous_hash is not None else None
    if details is not None and details[1] == previous_hash:
        emit_job("FILE_SKIPPED_UNCHANGED", path=path, hash=previous_hash)
        return 0, True
    if event is None:
        return 0, False

    if destination is not None:
        details = back_up_file(source, destination, path)
    size, checksum = details if details is not None else file_details(source)
    emit_job(event, path=path, size=size, checksum=checksum)
    return size, False


def run_job(
    job: Job, mount: Path, timestamp: str, destination: Path | None = None,
    backup_directories: Collection[Path] = (),
) -> None:
    """Report file selection and execute the configured strategy at the simulation time."""
    rules = [(pattern, compile_glob(pattern)) for pattern in job.exclude]
    emit_job = partial(emit, job_id=job.id)
    emit_job("JOB_STARTED", exclude_count=len(rules))

    strategy = job.strategy
    pack_strategy = strategy if strategy is not None and strategy.kind == "pack" else None
    state = destination_state(destination) if pack_strategy is None else {}
    if state:
        emit_job("DEST_STATE_LOADED", files_total=len(state))

    individual_event = _INDIVIDUAL_EVENTS.get(strategy.kind) if strategy else None
    if strategy is not None:
        emit_job("STRATEGY_SELECTED", kind=strategy.kind)

    directory = source_directory(mount, job.source)
    full_destination = destination if individual_event == "FILE_BACKED_UP" else None
    pack = (
        PackWriter(pack_strategy.max_pack_bytes, timestamp, emit_job, destination)
        if pack_strategy is not None else None
    )
    selected = excluded = total_size = skipped = 0
    for path in relative_files(directory, omit=backup_directories):
        match = next((pattern for pattern, regex in rules if regex.fullmatch(path)), None)
        if match is not None:
            excluded += 1
            emit_job("FILE_EXCLUDED", path=path, pattern=match)
            continue

        selected += 1
        if pack is not None:
            pack.add(directory / path, path)
            continue
        emit_job("FILE_SELECTED", path=path)
        size, unchanged = process_individual_file(
            directory / path, path, state.get(path), full_destination, individual_event, emit_job
        )
        total_size += size
        skipped += unchanged

    summary = {"selected": selected, "excluded": excluded}
    if pack is not None:
        pack.finish()
        summary.update(packs=pack.packs, total_size=pack.total_size)
        if pack.loaded_packs:
            summary.update(files_skipped_unchanged=pack.files_skipped, dest_state_files=0)
    elif individual_event is not None:
        summary["total_size"] = total_size
    if individual_event is not None or state:
        summary.update(files_skipped_unchanged=skipped, dest_state_files=len(state))
    emit_job("JOB_COMPLETED", **summary)


def simulate(
    schedule_path: Path, now: str, duration: float, mount: Path, backup: Path | None = None,
) -> None:
    """Evaluate the simulation window and run its eligible jobs in ID order."""
    timestamp = datetime.fromisoformat(now)
    if timestamp.tzinfo is None:
        raise ValueError("--now must include a UTC offset")
    if duration < 0:
        raise ValueError("--duration must be nonnegative")

    start = timestamp.astimezone(UTC).replace(second=0, microsecond=0)
    end = (start + timedelta(hours=duration)).replace(second=0, microsecond=0)
    timezone, jobs = load_schedule(schedule_path)
    backup = backup.resolve() if backup is not None else None
    destinations = [
        (job, destination_directory(backup, job.destination, job.id))
        for job in sorted(jobs, key=lambda job: job.id)
    ]
    backup_directories = {directory for _, directory in destinations if directory is not None}
    if backup is not None:
        backup_directories.add(backup)
    emit("SCHEDULE_PARSED", timezone=timezone.key, jobs_total=len(jobs))

    now_local = start.astimezone(timezone).isoformat()
    if now_local.endswith("+00:00"):
        now_local = now_local.removesuffix("+00:00") + "Z"
    mount = mount.resolve()
    for job, destination in destinations:
        if job.is_due(timezone, start, end):
            emit("JOB_ELIGIBLE", job_id=job.id, kind=job.kind, now_local=now_local)
            run_job(job, mount, now_local, destination, backup_directories)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--schedule", required=True, type=Path, help="YAML schedule path")
    parser.add_argument("--now", required=True, help="ISO 8601 timestamp with UTC offset")
    parser.add_argument("--duration", type=float, default=24, help="Window in hours (default: 24)")
    parser.add_argument("--mount", required=True, type=Path, help="Root directory for mount://")
    parser.add_argument("--backup", type=Path, help="Root directory for backup://")
    args = parser.parse_args()

    try:
        simulate(args.schedule, args.now, args.duration, args.mount, args.backup)
    except (OSError, tarfile.TarError, YAMLError, KeyError, TypeError, ValueError, OverflowError) as error:
        print(f"{parser.prog}: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
