"""Run scheduled backups and write their event history to stdout."""

import argparse
from contextlib import ExitStack
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import json
import os
from pathlib import Path
import re
import tarfile
from tempfile import NamedTemporaryFile, TemporaryFile
from zoneinfo import ZoneInfo

from ruamel.yaml import YAML, YAMLError


WEEKDAYS = {
    day: index
    for index, day in enumerate(("mon", "tue", "wed", "thu", "fri", "sat", "sun"))
}
DEFAULT_MAX_PACK_BYTES = 1048576


def emit(event, **fields):
    print(json.dumps({"event": event, **fields}, separators=(",", ":")))


def parse_duration(value):
    try:
        hours = Decimal(value)
    except InvalidOperation:
        raise argparse.ArgumentTypeError("duration must be a number of hours") from None
    if not hours.is_finite() or hours < 0:
        raise argparse.ArgumentTypeError("duration must be finite and nonnegative")
    # Trigger instants have whole-second precision, so round the bound down.
    numerator, denominator = hours.as_integer_ratio()
    try:
        return timedelta(seconds=numerator * 3600 // denominator)
    except OverflowError:
        raise argparse.ArgumentTypeError("duration is too large") from None


def within_window(local_time, zone, start, end):
    for fold in (0, 1):
        instant = local_time.replace(tzinfo=zone, fold=fold).astimezone(timezone.utc)
        # A local time in a daylight-saving gap cannot round-trip through UTC.
        if start <= instant <= end and instant.astimezone(zone).replace(tzinfo=None) == local_time:
            return True
    return False


def is_due(when, zone, start, end):
    kind = when["kind"]
    at = when["at"]
    if kind == "once":
        local_time = at if isinstance(at, datetime) else datetime.fromisoformat(at)
        if local_time.tzinfo is not None:
            raise ValueError("a once trigger must be a timestamp without a timezone")
        return within_window(local_time.replace(second=0, microsecond=0), zone, start, end)

    if kind not in ("daily", "weekly"):
        raise ValueError(f"unknown schedule kind {kind!r}")
    at_time = time.fromisoformat(at).replace(second=0, microsecond=0)
    if at_time.tzinfo is not None:
        raise ValueError("a recurring trigger must be a time without a timezone")
    days = None
    if kind == "weekly":
        days = {WEEKDAYS[day.lower()] for day in when["days"]}
        if not days:
            return False

    # A UTC offset is less than one day. Padding covers all possible local dates,
    # even when a clock transition moves the local date backward.
    first_day = max(date.min.toordinal(), start.date().toordinal() - 1)
    last_day = min(date.max.toordinal(), end.date().toordinal() + 1)
    for ordinal in range(first_day, last_day + 1):
        day = date.fromordinal(ordinal)
        if days is None or day.weekday() in days:
            if within_window(datetime.combine(day, at_time), zone, start, end):
                return True
    return False


def compile_glob(pattern):
    """Compile a case-sensitive glob against an entire POSIX relative path."""
    parts = []
    index = 0
    while index < len(pattern):
        char = pattern[index]
        if char == "*":
            start = index
            while index < len(pattern) and pattern[index] == "*":
                index += 1
            if index - start == 1:
                parts.append("[^/]*")
            elif (start == 0 or pattern[start - 1] == "/") and pattern[index:index + 1] == "/":
                parts.append("(?:[^/]+/)*")
                index += 1
            else:
                parts.append(".*")
            continue
        if char == "?":
            parts.append("[^/]")
        elif char == "[":
            first = index + 1
            negated = pattern[first:first + 1] == "!"
            if negated:
                first += 1
            # An initial ']' in the class is itself a member of the class.
            end = pattern.find("]", first + (pattern[first:first + 1] == "]"))
            if end == -1:
                parts.append(r"\[")
            else:
                members = re.escape(pattern[first:end]).replace(r"\-", "-")
                character_class = "[" + ("^" if negated else "") + members + "]"
                try:
                    re.compile(character_class)
                except re.error:
                    parts.append("[^/]" if negated else "(?!)")
                else:
                    parts.append("(?!/)" + character_class)
                index = end
        else:
            parts.append(re.escape(char))
        index += 1
    return re.compile("".join(parts), re.DOTALL)


def iter_files(source, ignored_directories=()):
    def raise_walk_error(error):
        raise error

    for directory, directories, filenames in os.walk(source, onerror=raise_walk_error):
        base = Path(directory)
        directories[:] = [name for name in directories if base / name not in ignored_directories]
        for name in filenames:
            path = base / name
            if path.is_file():
                yield path.relative_to(source).as_posix()


def checksum_file(stream, copy_to=None):
    digest = hashlib.sha256()
    size = 0
    while chunk := stream.read(1024 * 1024):
        digest.update(chunk)
        size += len(chunk)
        if copy_to is not None:
            copy_to.write(chunk)
    return size, f"sha256:{digest.hexdigest()}"


def destination_path(job, backup):
    uri = job["destination"]
    if not isinstance(uri, str) or not uri.startswith("backup://"):
        raise ValueError(f"invalid destination for {job['id']!r}: {uri!r}")
    relative = Path(uri[len("backup://"):].lstrip("/"))
    job_id = job["id"]
    if ".." in relative.parts or Path(job_id).parts != (job_id,) or job_id == "..":
        raise ValueError(f"invalid destination path for {job_id!r}")
    if backup is None:
        return None
    destination = backup / relative / job_id
    if destination.resolve() != destination:
        raise ValueError(f"destination for {job_id!r} traverses a symbolic link")
    return destination


def load_destination_state(destination):
    state = {}
    if destination is not None and destination.exists():
        for path in iter_files(destination):
            existing = destination / path
            if existing.suffix == ".tar" or existing.is_symlink():
                continue
            with existing.open("rb") as stream:
                _, state[path] = checksum_file(stream)
    return state


def write_backup(stream, destination, relative_path):
    path = destination / relative_path
    if path.parent.resolve() != path.parent:
        raise ValueError(f"backup path traverses a symbolic link: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as copy:
        temporary_path = Path(copy.name)
        try:
            size, checksum = checksum_file(stream, copy)
            copy.close()
            temporary_path.replace(path)
        finally:
            temporary_path.unlink(missing_ok=True)
    return size, checksum


class PackWriter:
    def __init__(self, output, job_id, timestamp, max_bytes, destination):
        self.output = output
        self.job_id = job_id
        self.timestamp = timestamp
        self.max_bytes = max_bytes
        self.destination = destination
        self.archive = None
        self.count = 0
        self.size = 0

    def add(self, path, stream):
        size = os.fstat(stream.fileno()).st_size
        if self.archive is not None and self.size + size > self.max_bytes:
            self.finish()
        if self.archive is None:
            self.output.seek(0)
            self.output.truncate()
            self.archive = tarfile.open(fileobj=self.output, mode="w", format=tarfile.GNU_FORMAT)
            self.count += 1

        entry = tarfile.TarInfo(path)
        entry.size = size
        entry.mtime = entry.uid = entry.gid = 0
        entry.mode = 0o644
        entry.uname = entry.gname = ""
        self.archive.addfile(entry, stream)
        self.size += size
        emit("FILE_PACKED", job_id=self.job_id, path=path, size=size, pack_id=self.count)
        if size > self.max_bytes:
            self.finish()
        return size

    def finish(self):
        if self.archive is None:
            return
        self.archive.close()
        self.output.seek(0)
        name = f"pack-{self.count}.tar"
        if self.destination is None:
            tar_size, checksum = checksum_file(self.output)
        else:
            tar_size, checksum = write_backup(self.output, self.destination, name)
        emit(
            "PACK_CREATED", job_id=self.job_id, name=name,
            size=self.size, timestamp=self.timestamp, checksum=checksum, tar_size=tar_size,
        )
        self.archive = None
        self.size = 0


def run_job(job, mount, timestamp, destination, backup_directories):
    job_id = job["id"]
    uri = job.get("source", "mount://") if "strategy" in job else job["source"]
    if not uri.startswith("mount://"):
        raise ValueError(f"invalid source for {job_id!r}: {uri!r}")
    source = (mount / uri[len("mount://"):].lstrip("/")).resolve()
    if not source.is_relative_to(mount):
        raise ValueError(f"source for {job_id!r} is outside the mount")
    if destination is not None and source.is_relative_to(destination):
        raise ValueError(f"source for {job_id!r} is inside its backup directory")

    rules = [(pattern, compile_glob(pattern)) for pattern in job.get("exclude", [])]
    emit("JOB_STARTED", job_id=job_id, exclude_count=len(rules))
    kind = None
    max_pack_bytes = DEFAULT_MAX_PACK_BYTES
    if "strategy" in job:
        strategy = job["strategy"]
        kind = strategy["kind"]
        if kind not in ("full", "pack", "verify"):
            raise ValueError(f"unknown backup strategy {kind!r}")
        if kind == "pack":
            options = strategy.get("options", {})
            if not isinstance(options, dict):
                raise ValueError("pack strategy options must be a mapping")
            max_pack_bytes = options.get("max_pack_bytes", DEFAULT_MAX_PACK_BYTES)
            if type(max_pack_bytes) is not int or max_pack_bytes < 0:
                raise ValueError("max_pack_bytes must be a nonnegative integer")
    state = {} if kind == "pack" else load_destination_state(destination)
    if state:
        emit("DEST_STATE_LOADED", job_id=job_id, files_total=len(state))
    if kind is not None:
        emit("STRATEGY_SELECTED", job_id=job_id, kind=kind)

    selected = excluded = total_size = skipped = 0
    summary = {}
    with ExitStack() as resources:
        pack = None
        if kind == "pack":
            output = resources.enter_context(TemporaryFile())
            pack = PackWriter(output, job_id, timestamp, max_pack_bytes, destination)

        for path in sorted(iter_files(source, backup_directories)):
            pattern = next((pattern for pattern, glob in rules if glob.fullmatch(path)), None)
            if pattern is not None:
                emit("FILE_EXCLUDED", job_id=job_id, path=path, pattern=pattern)
                excluded += 1
                continue
            emit("FILE_SELECTED", job_id=job_id, path=path)
            selected += 1
            if kind is None and path not in state:
                continue
            with (source / path).open("rb") as stream:
                if pack is not None:
                    total_size += pack.add(path, stream)
                    continue
                if kind != "full" or destination is None or path in state:
                    size, checksum = checksum_file(stream)
                    if state.get(path) == checksum:
                        emit("FILE_SKIPPED_UNCHANGED", job_id=job_id, path=path, hash=checksum)
                        skipped += 1
                        continue
                    if kind is None:
                        continue
                if kind == "full" and destination is not None:
                    stream.seek(0)
                    size, checksum = write_backup(stream, destination, path)
                event = "FILE_BACKED_UP" if kind == "full" else "FILE_VERIFIED"
                total_size += size
                emit(event, job_id=job_id, path=path, size=size, checksum=checksum)

        if pack is not None:
            pack.finish()
            summary["packs"] = pack.count
        if kind is not None:
            summary["total_size"] = total_size
        if kind != "pack":
            summary.update(files_skipped_unchanged=skipped, dest_state_files=len(state))
    emit("JOB_COMPLETED", job_id=job_id, selected=selected, excluded=excluded, **summary)


def run(schedule_path, now, duration, mount, backup=None):
    with schedule_path.open(encoding="utf-8") as stream:
        schedule = YAML(typ="safe").load(stream)
    if schedule["version"] != 1:
        raise ValueError("unsupported schedule version")
    timezone_name = schedule.get("timezone", "UTC")
    zone = ZoneInfo(timezone_name)
    jobs = schedule["jobs"]
    jobs_with_destinations = [(job, destination_path(job, backup)) for job in jobs]
    backup_directories = {path for _, path in jobs_with_destinations if path is not None}
    if backup is not None and backup != mount and backup.is_relative_to(mount):
        backup_directories.add(backup)

    now = datetime.fromisoformat(now)
    if now.tzinfo is None:
        raise ValueError("--now must include a UTC offset")
    start = now.astimezone(timezone.utc).replace(second=0, microsecond=0)
    end = start + duration
    now_local = start.astimezone(zone).isoformat()
    if now_local.endswith("+00:00"):
        now_local = now_local[:-6] + "Z"
    emit("SCHEDULE_PARSED", timezone=timezone_name, jobs_total=len(jobs))

    due_jobs = (
        (job, destination) for job, destination in jobs_with_destinations
        if job.get("enabled", True) and is_due(job["when"], zone, start, end)
    )
    for job, destination in sorted(due_jobs, key=lambda entry: entry[0]["id"]):
        emit("JOB_ELIGIBLE", job_id=job["id"], kind=job["when"]["kind"], now_local=now_local)
        run_job(job, mount, now_local, destination, backup_directories)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--schedule", required=True, type=Path, help="YAML schedule file")
    parser.add_argument("--now", required=True, help="ISO 8601 time with a UTC offset")
    parser.add_argument("--duration", type=parse_duration, default="24", help="hours to simulate")
    parser.add_argument("--mount", required=True, type=Path, help="mount:// root directory")
    parser.add_argument("--backup", type=Path, help="backup:// root directory")
    args = parser.parse_args()
    try:
        backup = args.backup.resolve() if args.backup is not None else None
        run(args.schedule, args.now, args.duration, args.mount.resolve(), backup)
    except (KeyError, OSError, OverflowError, TypeError, ValueError, YAMLError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
