import argparse
import fnmatch
import hashlib
import json
import re
import tarfile
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryFile
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml


UTC = timezone.utc
WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
GLOB_TOKENS = re.compile(r"(?<![^/])\*\*/|\*\*|\*|\?|\[!?\]?[^\]]*\]|.", re.DOTALL)
GLOB_REGEX = {"**/": "(?:[^/]+/)*", "**": ".*", "*": "[^/]*", "?": "[^/]"}
FILE_EVENTS = {"full": "FILE_BACKED_UP", "verify": "FILE_VERIFIED"}
DEFAULT_MAX_PACK_BYTES = 1048576
PACK_NAME = re.compile(r"pack-([1-9][0-9]*)\.tar")


@dataclass
class PackState:
    checksum: str
    size: int
    members: list[tuple[str, int, str]]


class ScheduleLoader(yaml.SafeLoader):
    def resolve(self, kind, value, implicit):
        # PyYAML otherwise interprets some unquoted HH:MM values as integers.
        if kind is yaml.ScalarNode and re.fullmatch(r"[0-9]{2}:[0-9]{2}", value):
            return "tag:yaml.org,2002:str"
        return super().resolve(kind, value, implicit)


def emit(event, **fields):
    print(json.dumps({"event": event, **fields}, separators=(",", ":")))


def compile_glob(pattern):
    parts = []
    for token in GLOB_TOKENS.findall(pattern):
        if token in GLOB_REGEX:
            parts.append(GLOB_REGEX[token])
        elif len(token) > 1 and token.startswith("["):
            # Reuse fnmatch's character-class syntax, without its end anchor.
            character_class = fnmatch.translate(token)[:-2]
            parts.append("(?!/)" + character_class)
        else:
            parts.append(re.escape(token))
    return re.compile("".join(parts), re.DOTALL)


def trigger_in_window(local_trigger, zone, start, end):
    for fold in (0, 1):
        instant = local_trigger.replace(tzinfo=zone, fold=fold).astimezone(UTC)
        if start <= instant <= end:
            # A nonexistent clock time will round-trip to a different time.
            if instant.astimezone(zone).replace(tzinfo=None) == local_trigger:
                return True
    return False


def job_is_due(when, zone, start, end):
    kind = when["kind"]
    if kind == "once":
        trigger = datetime.fromisoformat(str(when["at"]))
        if trigger.tzinfo is not None:
            raise ValueError("A once trigger must use a timestamp without a timezone")
        return trigger_in_window(trigger.replace(second=0, microsecond=0), zone, start, end)

    trigger_time = time.fromisoformat(when["at"])
    if kind == "daily":
        days = WEEKDAYS
    elif kind == "weekly":
        days = {day.lower() for day in when["days"]}
    else:
        raise ValueError(f"Unknown schedule kind {kind!r}")
    if not days:
        return False

    # Local dates can fall on either side of their corresponding UTC dates.
    first_day = max(date.min.toordinal(), start.toordinal() - 1)
    last_day = min(date.max.toordinal(), end.toordinal() + 1)
    for ordinal in range(first_day, last_day + 1):
        day = date.fromordinal(ordinal)
        if WEEKDAYS[day.weekday()] in days:
            if trigger_in_window(datetime.combine(day, trigger_time), zone, start, end):
                return True
    return False


def select_files(source, patterns, job_id, counts, backup_subtree, report=emit):
    paths = sorted(
        path.relative_to(source).as_posix()
        for path in source.rglob("*")
        if (backup_subtree is None or not path.is_relative_to(backup_subtree)) and path.is_file()
    )
    for path in paths:
        for rule, matcher in patterns:
            if matcher.fullmatch(path):
                report("FILE_EXCLUDED", job_id=job_id, path=path, pattern=rule)
                counts["excluded"] += 1
                break
        else:
            report("FILE_SELECTED", job_id=job_id, path=path)
            counts["selected"] += 1
            yield path


def fingerprint(file, copy_to=None):
    digest = hashlib.sha256()
    size = 0
    while chunk := file.read(1024 * 1024):
        digest.update(chunk)
        size += len(chunk)
        if copy_to is not None:
            copy_to.write(chunk)
    return size, f"sha256:{digest.hexdigest()}"


def load_destination_state(destination):
    state = {}
    if destination is not None:
        for path in destination.rglob("*"):
            if path.suffix != ".tar" and not path.is_symlink() and path.is_file():
                with path.open("rb") as file:
                    _, checksum = fingerprint(file)
                state[path.relative_to(destination).as_posix()] = checksum
    return state


@contextmanager
def backup_output(destination, path):
    if destination is None:
        with TemporaryFile() as file:
            yield file
        return

    target = destination / path
    if not target.parent.resolve().is_relative_to(destination):
        raise ValueError(f"Backup path {path!r} is outside the job destination")
    target.parent.mkdir(parents=True, exist_ok=True)
    file = NamedTemporaryFile(dir=target.parent, delete=False)
    temporary_path = Path(file.name)
    try:
        with file:
            yield file
        temporary_path.replace(target)
    finally:
        temporary_path.unlink(missing_ok=True)


def process_individual_files(files, source, job_id, kind, destination, state):
    total_size = skipped = 0
    for path in files:
        with (source / path).open("rb") as file:
            existing_checksum = state.get(path)
            if existing_checksum is not None or kind == "verify" or destination is None:
                size, checksum = fingerprint(file)
                if checksum == existing_checksum:
                    emit("FILE_SKIPPED_UNCHANGED", job_id=job_id, path=path, hash=checksum)
                    skipped += 1
                    continue
            if kind == "full" and destination is not None:
                file.seek(0)
                with backup_output(destination, path) as backup:
                    size, checksum = fingerprint(file, copy_to=backup)
        emit(FILE_EVENTS[kind], job_id=job_id, path=path, size=size, checksum=checksum)
        total_size += size
    return total_size, skipped


def load_packs(destination, job_id):
    packs = {}
    if destination is None or not destination.is_dir():
        return packs

    paths = []
    for path in destination.iterdir():
        match = PACK_NAME.fullmatch(path.name)
        if match and not path.is_symlink() and path.is_file():
            paths.append((int(match[1]), path))

    for pack_id, path in sorted(paths):
        members = []
        size = 0
        with path.open("rb") as archive_bytes:
            _, checksum = fingerprint(archive_bytes)
            archive_bytes.seek(0)
            with tarfile.open(fileobj=archive_bytes, mode="r:") as archive:
                for member in archive:
                    if member.isfile():
                        with archive.extractfile(member) as file:
                            member_size, member_hash = fingerprint(file)
                        members.append((member.name, member_size, member_hash))
                        size += member_size
        packs[pack_id] = PackState(checksum, size, members)
        emit("PACK_LOADED", job_id=job_id, name=path.name,
             files_total=len(members), checksum=checksum)
    return packs


def unchanged_pack_members(previous, entries, source):
    if previous is None:
        return {}
    old_members = {path: (size, checksum) for path, size, checksum in previous.members}
    unchanged = {}
    for path, size, _ in entries:
        old_fingerprint = old_members.get(path)
        if old_fingerprint is None or old_fingerprint[0] != size:
            continue
        with (source / path).open("rb") as file:
            if fingerprint(file) == old_fingerprint:
                unchanged[path] = old_fingerprint[1]
    return unchanged


def write_pack(destination, name, entries, source):
    with backup_output(destination, name) as archive_bytes:
        with tarfile.open(fileobj=archive_bytes, mode="w", format=tarfile.GNU_FORMAT) as archive:
            for path, size, _ in entries:
                # TarInfo defaults to zero uid/gid/mtime and empty user/group names.
                info = tarfile.TarInfo(path)
                info.size = size
                info.mode = 0o644
                with (source / path).open("rb") as file:
                    archive.addfile(info, file)
        archive_bytes.seek(0)
        return fingerprint(archive_bytes)


def pack_files(files, source, job_id, max_pack_bytes, timestamp, destination,
               existing, selection_events):
    def report_selection(events):
        for event, fields in events:
            emit(event, **fields)
        events.clear()

    entries = ((path, (source / path).stat().st_size) for path in files)
    entry = next(entries, None)
    packs = total_size = skipped = 0
    while entry is not None:
        packs += 1
        pack_size = 0
        group = []
        name = f"pack-{packs}.tar"
        while entry is not None:
            path, size = entry
            group.append((path, size, selection_events.copy()))
            selection_events.clear()
            pack_size += size
            if pack_size > max_pack_bytes:
                # Oversized files get their own pack.
                break
            entry = next(entries, None)
            if entry is not None and pack_size + entry[1] > max_pack_bytes:
                break

        previous = existing.get(packs)
        unchanged = unchanged_pack_members(previous, group, source)
        pack_unchanged = previous is not None and previous.members == [
            (path, size, unchanged.get(path)) for path, size, _ in group
        ]
        if not pack_unchanged:
            tar_size, checksum = write_pack(destination, name, group, source)

        for path, size, events in group:
            report_selection(events)
            if path in unchanged:
                emit("PACK_SKIP_UNCHANGED", job_id=job_id, pack_id=packs,
                     path=path, size=size, hash=unchanged[path])
            else:
                emit("FILE_PACKED", job_id=job_id, path=path, size=size, pack_id=packs)
        skipped += len(unchanged)

        if pack_unchanged:
            emit("PACK_UNCHANGED", job_id=job_id, name=name, checksum=previous.checksum)
        else:
            # Keep the existing lookahead order when a pack is written.
            report_selection(selection_events)
            fields = dict(job_id=job_id, name=name, size=pack_size,
                          timestamp=timestamp, checksum=checksum, tar_size=tar_size)
            if previous is None:
                emit("PACK_CREATED", **fields)
            else:
                emit("PACK_UPDATED", **fields, old_size=previous.size,
                     old_checksum=previous.checksum)

        total_size += pack_size
        if pack_size > max_pack_bytes:
            entry = next(entries, None)
    report_selection(selection_events)

    for pack_id in existing:
        if pack_id > packs:
            (destination / f"pack-{pack_id}.tar").unlink(missing_ok=True)
    return packs, total_size, skipped


def job_destination(job, backup):
    job_id = job["id"]
    uri = job.get("destination")
    if not isinstance(uri, str) or not uri.startswith("backup://"):
        raise ValueError(f"Job {job_id!r} must specify a backup:// destination")
    if not isinstance(job_id, str) or Path(job_id).name != job_id or job_id in ("", ".", ".."):
        raise ValueError(f"Invalid job ID {job_id!r} for a backup directory")

    relative = Path(uri.removeprefix("backup://").lstrip("/"))
    if ".." in relative.parts:
        raise ValueError(f"Job {job_id!r} destination is outside the backup root")
    if backup is None:
        return None
    destination = (backup / relative).resolve()
    job_directory = (destination / job_id).resolve()
    if not destination.is_relative_to(backup) or destination not in job_directory.parents:
        raise ValueError(f"Job {job_id!r} destination is outside the backup root")
    return job_directory


def run_job(job, mount, timestamp, backup, destination):
    job_id = job["id"]
    source_uri = job.get("source", "mount://")
    if not source_uri.startswith("mount://"):
        raise ValueError(f"Job {job_id!r} must use a mount:// source")
    source = (mount / source_uri.removeprefix("mount://").lstrip("/")).resolve()
    if not source.is_relative_to(mount):
        raise ValueError(f"Job {job_id!r} source is outside the mount")

    patterns = [(rule, compile_glob(rule)) for rule in job.get("exclude", [])]
    strategy = job.get("strategy")
    kind = strategy["kind"] if strategy is not None else None
    emit("JOB_STARTED", job_id=job_id, exclude_count=len(patterns))
    counts = {"selected": 0, "excluded": 0}
    state = load_destination_state(destination) if kind != "pack" else {}
    if state:
        emit("DEST_STATE_LOADED", job_id=job_id, files_total=len(state))

    backup_subtree = backup if backup is not None and source in backup.parents else None
    if backup_subtree is None and destination is not None and source in destination.parents:
        backup_subtree = destination
    selection_events = []

    def defer_selection(event, **fields):
        selection_events.append((event, fields))

    report = defer_selection if kind == "pack" else emit
    files = select_files(source, patterns, job_id, counts, backup_subtree, report)
    if strategy is None:
        for _ in files:
            pass
    else:
        emit("STRATEGY_SELECTED", job_id=job_id, kind=kind)
        if kind in FILE_EVENTS:
            counts["total_size"], counts["files_skipped_unchanged"] = process_individual_files(
                files, source, job_id, kind, destination, state,
            )
            counts["dest_state_files"] = len(state)
        elif kind == "pack":
            options = strategy.get("options", {})
            max_pack_bytes = options.get("max_pack_bytes", DEFAULT_MAX_PACK_BYTES)
            if type(max_pack_bytes) is not int or max_pack_bytes < 0:
                raise ValueError("max_pack_bytes must be a nonnegative integer")
            existing = load_packs(destination, job_id)
            counts["packs"], counts["total_size"], skipped = pack_files(
                files, source, job_id, max_pack_bytes, timestamp, destination,
                existing, selection_events,
            )
            if existing:
                counts.update(files_skipped_unchanged=skipped, dest_state_files=0)
        else:
            raise ValueError(f"Unknown strategy kind {kind!r}")
    emit("JOB_COMPLETED", job_id=job_id, **counts)


def main():
    parser = argparse.ArgumentParser(description="Run scheduled backup jobs.")
    parser.add_argument("--schedule", type=Path, required=True)
    parser.add_argument("--now", required=True)
    parser.add_argument("--duration", type=float, default=24)
    parser.add_argument("--mount", type=Path, required=True)
    parser.add_argument("--backup", type=Path, help="Root directory for backup:// destinations")
    args = parser.parse_args()

    try:
        with args.schedule.open(encoding="utf-8") as schedule_file:
            schedule = yaml.load(schedule_file, Loader=ScheduleLoader)
        timezone_name = schedule.get("timezone", "UTC")
        zone = ZoneInfo(timezone_name)
        jobs = schedule["jobs"]
        now_text = args.now[:-1] + "+00:00" if args.now.endswith(("Z", "z")) else args.now
        now = datetime.fromisoformat(now_text)
        if now.tzinfo is None:
            now = now.replace(tzinfo=zone)
        start = now.replace(second=0, microsecond=0).astimezone(UTC)
        if args.duration < 0:
            raise ValueError("--duration must be nonnegative")
        end = start + timedelta(hours=args.duration)
        now_local = start.astimezone(zone).isoformat()
        timestamp = start.isoformat().replace("+00:00", "Z")
        mount = args.mount.resolve()
        backup = args.backup.resolve() if args.backup is not None else None
        jobs_with_destinations = [(job, job_destination(job, backup)) for job in jobs]

        emit("SCHEDULE_PARSED", timezone=timezone_name, jobs_total=len(jobs))
        due_jobs = (
            (job, destination) for job, destination in jobs_with_destinations
            if job.get("enabled", True) and job_is_due(job["when"], zone, start, end)
        )
        for job, destination in sorted(due_jobs, key=lambda entry: entry[0]["id"]):
            emit("JOB_ELIGIBLE", job_id=job["id"], kind=job["when"]["kind"], now_local=now_local)
            run_job(job, mount, timestamp, backup, destination)
    except (OSError, ValueError, OverflowError, ZoneInfoNotFoundError, yaml.YAMLError,
            tarfile.TarError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
