"""Run due backup jobs and write their event history to standard output."""

import argparse
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tarfile import TarError

import yaml

from backup_destination import destination_file, job_destination, load_destination_state
from backup_files import classify_files, source_directory
from backup_packs import PackWriter, load_packs, pack_name
from backup_strategies import backup_file, verify_file
from schedule import Job, read_schedule


def emit(event: str, **fields: str | int) -> None:
    print(json.dumps({"event": event, **fields}, separators=(",", ":")))


def run_job(job: Job, mount: Path, timestamp: str, backup: Path | None = None) -> None:
    directory = source_directory(mount, job.source)
    destination = job_destination(backup, job.destination, job.id) if backup is not None else None
    strategy = job.strategy
    kind = strategy.kind if strategy is not None else None
    if destination is not None and kind in ("full", "pack") and directory.is_relative_to(destination):
        raise ValueError(f"source directory overlaps its backup destination: {directory}")

    emit("JOB_STARTED", job_id=job.id, exclude_count=len(job.exclude))
    state = load_destination_state(destination) if destination is not None and kind != "pack" else {}
    if state:
        emit("DEST_STATE_LOADED", job_id=job.id, files_total=len(state))
    if strategy is not None:
        emit("STRATEGY_SELECTED", job_id=job.id, kind=strategy.kind)

    backup_tree = None
    for candidate in (backup, destination):
        if candidate is not None and candidate != directory and candidate.is_relative_to(directory):
            backup_tree = candidate
            break

    packer = None
    if strategy is not None and strategy.kind == "pack":
        existing = load_packs(destination)
        for pack_id, pack in existing.items():
            emit(
                "PACK_LOADED", job_id=job.id, name=pack_name(pack_id),
                files_total=pack.files_total, checksum=pack.checksum,
            )
        packer = PackWriter(directory, strategy.max_pack_bytes, timestamp, destination, existing)
    summary = process_files(job, directory, destination, state, backup_tree, packer)
    emit("JOB_COMPLETED", job_id=job.id, **summary)


def process_files(
    job: Job,
    directory: Path,
    destination: Path | None,
    state: dict[str, str],
    backup_tree: Path | None,
    packer: PackWriter | None,
) -> dict[str, int]:
    kind = job.strategy.kind if job.strategy is not None else None
    selected = excluded = skipped = total_size = 0
    for path, pattern in classify_files(directory, job.exclude, backup_tree):
        if pattern is not None:
            emit("FILE_EXCLUDED", job_id=job.id, path=path, pattern=pattern)
            excluded += 1
            continue

        selected += 1
        if packer is not None:
            for event, fields in packer.add(path):
                emit(event, job_id=job.id, **fields)
            continue

        emit("FILE_SELECTED", job_id=job.id, path=path)
        source = directory / path
        previous = state.get(path)
        if previous is not None or kind == "verify":
            size, checksum = verify_file(source)
            if checksum == previous:
                emit("FILE_SKIPPED_UNCHANGED", job_id=job.id, path=path, hash=checksum)
                skipped += 1
                continue

        if kind == "full":
            target = destination_file(destination, path) if destination is not None else None
            size, checksum = backup_file(source, target)
            emit("FILE_BACKED_UP", job_id=job.id, path=path, size=size, checksum=checksum)
            total_size += size
        elif kind == "verify":
            emit("FILE_VERIFIED", job_id=job.id, path=path, size=size, checksum=checksum)
            total_size += size

    summary = {"selected": selected, "excluded": excluded}
    if packer is not None:
        for event, fields in packer.finish():
            emit(event, job_id=job.id, **fields)
        summary["packs"] = packer.count
        total_size = packer.total_size
        skipped = packer.skipped
    if kind is not None:
        summary["total_size"] = total_size
    if kind in ("full", "verify") or state or (packer is not None and packer.existing):
        summary.update(files_skipped_unchanged=skipped, dest_state_files=len(state))
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--schedule", required=True, type=Path, help="YAML schedule file")
    parser.add_argument("--now", required=True, type=datetime.fromisoformat, help="ISO 8601 time")
    parser.add_argument("--duration", default=24, type=float, help="window length in hours")
    parser.add_argument("--mount", required=True, type=Path, help="root of mount:// sources")
    parser.add_argument("--backup", type=Path, help="root of backup:// destinations")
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
        backup = args.backup.resolve() if args.backup is not None else None

        emit("SCHEDULE_PARSED", timezone=schedule.timezone.key, jobs_total=len(schedule.jobs))
        timestamp = start.isoformat().replace("+00:00", "Z")
        now_local = start.astimezone(schedule.timezone).isoformat().replace("+00:00", "Z")
        for job in sorted(schedule.jobs, key=lambda job: job.id):
            if job.is_due(start, end, schedule.timezone):
                emit("JOB_ELIGIBLE", job_id=job.id, kind=job.kind, now_local=now_local)
                run_job(job, mount, timestamp, backup)
    except (KeyError, OSError, OverflowError, TarError, TypeError, ValueError, yaml.YAMLError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
