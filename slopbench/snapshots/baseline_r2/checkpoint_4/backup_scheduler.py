import argparse
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from fnmatch import translate as translate_component
import hashlib
import json
import os
from pathlib import Path
import re
import tarfile
from tempfile import NamedTemporaryFile, TemporaryDirectory
from zoneinfo import ZoneInfo

import yaml


WEEKDAYS = {day: index for index, day in enumerate(
    ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
)}
CHARACTER_CLASS = re.compile(r"\[!?\]?[^\]]*\]")
PACK_NAME = re.compile(r"pack-([1-9][0-9]*)\.tar")


def emit(event, **fields):
    print(json.dumps({"event": event, **fields}, separators=(",", ":")))


def utc_minute(timestamp):
    return timestamp.replace(second=0, microsecond=0).astimezone(UTC)


def occurs_in_window(wall_time, timezone, start, end):
    # Round-trip through UTC to skip nonexistent times and check both folds.
    for fold in (0, 1):
        instant = wall_time.replace(tzinfo=timezone, fold=fold).astimezone(UTC)
        if start <= instant <= end:
            if instant.astimezone(timezone).replace(tzinfo=None) == wall_time:
                return True
    return False


def is_due(when, timezone, start, end):
    kind = when["kind"]
    if kind == "once":
        wall_time = datetime.fromisoformat(when["at"]).replace(second=0, microsecond=0)
        return occurs_in_window(wall_time, timezone, start, end)

    if kind not in {"daily", "weekly"}:
        raise ValueError(f"Unknown job kind: {kind}")

    at = time.fromisoformat(when["at"])
    days = {WEEKDAYS[day.lower()] for day in when["days"]} if kind == "weekly" else None

    # UTC offsets have magnitude less than one day. Include neighboring dates
    # so that any local day touched by the UTC window is considered.
    first_day = max(date.min.toordinal(), start.date().toordinal() - 1)
    last_day = min(date.max.toordinal(), end.date().toordinal() + 1)
    for ordinal in range(first_day, last_day + 1):
        day = date.fromordinal(ordinal)
        if days is None or day.weekday() in days:
            if occurs_in_window(datetime.combine(day, at), timezone, start, end):
                return True
    return False


def compile_glob(pattern):
    parts = []
    index = 0
    while index < len(pattern):
        char = pattern[index]
        if pattern.startswith("**", index):
            end = index + 2
            while end < len(pattern) and pattern[end] == "*":
                end += 1
            if (index == 0 or pattern[index - 1] == "/") and pattern[end:end + 1] == "/":
                parts.append(r"(?:[^/]+/)*")
                end += 1
            else:
                parts.append(r".*")
            index = end
            continue
        if char == "*":
            parts.append(r"[^/]*")
        elif char == "?":
            parts.append(r"[^/]")
        elif char == "[" and (match := CHARACTER_CLASS.match(pattern, index)):
            # Use fnmatch's character class handling for ranges and negation.
            component = translate_component(match.group()).removesuffix(r"\Z").removesuffix(r"\z")
            parts.append(r"(?!/)" + component)
            index = match.end()
            continue
        else:
            parts.append(re.escape(char))
        index += 1
    return re.compile("".join(parts), re.DOTALL)


def read_file(path, copy=None):
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as source:
        while chunk := source.read(1024 * 1024):
            if copy is not None:
                copy.write(chunk)
            digest.update(chunk)
            size += len(chunk)
    return size, f"sha256:{digest.hexdigest()}"


def job_destination(job, backup):
    job_id = job["id"]
    destination = job.get("destination", "")
    if not isinstance(destination, str) or not destination.startswith("backup://"):
        raise ValueError(f"Invalid destination for {job_id}: {destination}")
    if Path(job_id).name != job_id or job_id in {"", ".", ".."}:
        raise ValueError(f"Invalid job ID: {job_id}")
    relative_destination = Path(destination.removeprefix("backup://").lstrip("/"))
    if ".." in relative_destination.parts:
        raise ValueError(f"Destination for {job_id} is outside the backup root: {destination}")
    if backup is None:
        return None
    directory = backup / relative_destination / job_id
    if not directory.parent.resolve().is_relative_to(backup) or directory.is_symlink():
        raise ValueError(f"Destination for {job_id} is outside the backup root: {destination}")
    return directory.resolve()


def load_dest_state(directory):
    state = {}
    if directory is not None:
        for current, _, filenames in os.walk(directory):
            for filename in filenames:
                path = Path(current, filename)
                if path.suffix != ".tar" and not path.is_symlink() and path.is_file():
                    _, checksum = read_file(path)
                    state[path.relative_to(directory).as_posix()] = checksum
    return state


def store_file(source, directory, relative_path):
    path = directory / relative_path
    if not path.parent.resolve().is_relative_to(directory):
        raise ValueError(f"Backup path is outside the job destination: {relative_path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as copy:
        staged = Path(copy.name)
        try:
            result = read_file(source, copy)
            copy.close()
            staged.replace(path)
        finally:
            staged.unlink(missing_ok=True)
    return result


@dataclass
class ExistingPack:
    path: Path
    checksum: str
    size: int
    files_total: int
    files: dict


def load_packs(directory, job_id):
    if directory is None or not directory.exists():
        return {}

    paths = {}
    for path in directory.iterdir():
        match = PACK_NAME.fullmatch(path.name)
        if match and not path.is_symlink() and path.is_file():
            paths[int(match[1])] = path

    packs = {}
    for pack_id, path in sorted(paths.items()):
        files = {}
        files_total = size = 0
        with path.open("rb") as stream:
            checksum = "sha256:" + hashlib.file_digest(stream, "sha256").hexdigest()
            stream.seek(0)
            with tarfile.open(fileobj=stream, mode="r:") as archive:
                for entry in archive:
                    if entry.isfile():
                        with archive.extractfile(entry) as source:
                            digest = hashlib.file_digest(source, "sha256").hexdigest()
                        files[entry.name.removeprefix("./")] = (entry.size, f"sha256:{digest}")
                        files_total += 1
                        size += entry.size
        packs[pack_id] = ExistingPack(path, checksum, size, files_total, files)
        emit("PACK_LOADED", job_id=job_id, name=path.name, files_total=files_total, checksum=checksum)
    return packs


class HashingReader:
    def __init__(self, source):
        self.source = source
        self.digest = hashlib.sha256()

    def read(self, size):
        chunk = self.source.read(size)
        self.digest.update(chunk)
        return chunk


class PackWriter:
    def __init__(self, directory, job_id, timestamp, limit, destination, previous_packs):
        self.directory = directory
        self.destination = destination
        self.job_id = job_id
        self.timestamp = timestamp
        self.limit = limit
        self.previous_packs = previous_packs
        self.count = 0
        self.size = 0
        self.archive = None
        self.files_total = 0
        self.unchanged_files = 0
        self.skipped = 0

    def add(self, path, relative_path):
        with path.open("rb") as source:
            size = os.fstat(source.fileno()).st_size
            starts_new_pack = self.archive is not None and self.size + size > self.limit
            # Report an unchanged pack before selecting the first file of the next pack.
            if starts_new_pack and self.matches(self.previous_packs.get(self.count + 1)):
                self.finish()
                starts_new_pack = False
            emit("FILE_SELECTED", job_id=self.job_id, path=relative_path)
            if starts_new_pack:
                self.finish()
            pack_id = self.count + 1
            if self.archive is None:
                archive_path = self.directory / f"pack-{pack_id}.tar"
                self.archive = tarfile.open(archive_path, mode="w", format=tarfile.GNU_FORMAT)

            entry = tarfile.TarInfo(relative_path)
            entry.size = size
            entry.mtime = entry.uid = entry.gid = 0
            entry.mode = 0o644
            entry.uname = entry.gname = ""
            previous = self.previous_packs.get(pack_id)
            old_file = previous.files.get(relative_path) if previous is not None else None
            checksum = None
            if old_file is not None and old_file[0] == size:
                reader = HashingReader(source)
                self.archive.addfile(entry, reader)
                checksum = f"sha256:{reader.digest.hexdigest()}"
            else:
                self.archive.addfile(entry, source)
            self.size += size
            self.files_total += 1
            if old_file == (size, checksum):
                self.unchanged_files += 1
                self.skipped += 1
                emit("PACK_SKIP_UNCHANGED", job_id=self.job_id, pack_id=pack_id,
                     path=relative_path, size=size, hash=checksum)
            else:
                emit("FILE_PACKED", job_id=self.job_id, path=relative_path, size=size, pack_id=pack_id)
            if size > self.limit:
                self.finish()
        return size

    def matches(self, previous):
        return (previous is not None and
                self.files_total == self.unchanged_files == previous.files_total)

    def finish(self):
        if self.archive is None:
            return
        path = Path(self.archive.name)
        self.close()
        self.count += 1
        previous = self.previous_packs.get(self.count)
        if self.matches(previous):
            path.unlink()
            emit("PACK_UNCHANGED", job_id=self.job_id, name=path.name, checksum=previous.checksum)
        else:
            tar_size, checksum = read_file(path)
            if self.destination is not None:
                self.destination.mkdir(parents=True, exist_ok=True)
                path.replace(self.destination / path.name)
            else:
                path.unlink()
            fields = dict(job_id=self.job_id, name=path.name, size=self.size,
                          timestamp=self.timestamp, checksum=checksum, tar_size=tar_size)
            if previous is None:
                emit("PACK_CREATED", **fields)
            else:
                emit("PACK_UPDATED", **fields, old_size=previous.size, old_checksum=previous.checksum)
        self.size = 0
        self.files_total = 0
        self.unchanged_files = 0

    def remove_surplus_packs(self):
        for pack_id, previous in self.previous_packs.items():
            if pack_id > self.count:
                previous.path.unlink(missing_ok=True)

    def close(self):
        if self.archive is not None:
            self.archive.close()
            self.archive = None


def run_job(job, mount, now_local, destination, backup_directories):
    job_id = job["id"]
    source = job["source"]
    if not source.startswith("mount://"):
        raise ValueError(f"Invalid source for {job_id}: {source}")
    root = (mount / source.removeprefix("mount://").lstrip("/")).resolve()
    if not root.is_relative_to(mount):
        raise ValueError(f"Source for {job_id} is outside the mount: {source}")

    rules = [(pattern, compile_glob(pattern)) for pattern in job.get("exclude", [])]
    emit("JOB_STARTED", job_id=job_id, exclude_count=len(rules))
    strategy = job.get("strategy")
    kind = strategy["kind"] if strategy is not None else None
    incremental = kind in {"full", "verify"}
    dest_state = load_dest_state(destination) if incremental else {}
    if dest_state:
        emit("DEST_STATE_LOADED", job_id=job_id, files_total=len(dest_state))
    if strategy is not None:
        if kind not in {"full", "pack", "verify"}:
            raise ValueError(f"Unknown strategy kind: {kind}")
        emit("STRATEGY_SELECTED", job_id=job_id, kind=kind)
    previous_packs = load_packs(destination, job_id) if kind == "pack" else {}

    paths = []
    for directory, subdirectories, filenames in os.walk(root):
        subdirectories[:] = [name for name in subdirectories
                             if Path(directory, name) not in backup_directories]
        for filename in filenames:
            path = Path(directory, filename)
            if path.is_file():
                paths.append(path.relative_to(root).as_posix())

    selected = excluded = total_size = skipped = 0
    summary = {}
    with ExitStack() as stack:
        pack = None
        if kind == "pack":
            limit = int(strategy.get("options", {}).get("max_pack_bytes", 1048576))
            staging_parent = None
            if destination is not None:
                staging_parent = destination.parent
                staging_parent.mkdir(parents=True, exist_ok=True)
            directory = Path(stack.enter_context(TemporaryDirectory(dir=staging_parent)))
            pack = PackWriter(directory, job_id, now_local, limit, destination, previous_packs)
            stack.callback(pack.close)

        for path in sorted(paths):
            for pattern, rule in rules:
                if rule.fullmatch(path):
                    emit("FILE_EXCLUDED", job_id=job_id, path=path, pattern=pattern)
                    excluded += 1
                    break
            else:
                selected += 1
                if pack is not None:
                    total_size += pack.add(root / path, path)
                    continue
                emit("FILE_SELECTED", job_id=job_id, path=path)
                if incremental:
                    source_path = root / path
                    previous = dest_state.get(path)
                    if kind == "full" and destination is not None and previous is None:
                        size, checksum = store_file(source_path, destination, path)
                    else:
                        size, checksum = read_file(source_path)
                        if checksum == previous:
                            skipped += 1
                            emit("FILE_SKIPPED_UNCHANGED", job_id=job_id, path=path, hash=checksum)
                            continue
                        if kind == "full" and destination is not None:
                            size, checksum = store_file(source_path, destination, path)
                    event = "FILE_BACKED_UP" if kind == "full" else "FILE_VERIFIED"
                    emit(event, job_id=job_id, path=path, size=size, checksum=checksum)
                    total_size += size

        if pack is not None:
            pack.finish()
            pack.remove_surplus_packs()
            summary["packs"] = pack.count
            if previous_packs:
                summary.update(files_skipped_unchanged=pack.skipped, dest_state_files=0)
        if kind is not None:
            summary["total_size"] = total_size
        if incremental:
            summary.update(files_skipped_unchanged=skipped, dest_state_files=len(dest_state))
    emit("JOB_COMPLETED", job_id=job_id, selected=selected, excluded=excluded, **summary)


def duration_minutes(value):
    try:
        hours = Decimal(value)
    except InvalidOperation:
        raise argparse.ArgumentTypeError("duration must be a nonnegative number") from None
    if not hours.is_finite() or hours < 0:
        raise argparse.ArgumentTypeError("duration must be a nonnegative number")
    numerator, denominator = hours.as_integer_ratio()
    return numerator * 60 // denominator


def main():
    parser = argparse.ArgumentParser(description="Run scheduled backups and emit JSON Lines.")
    parser.add_argument("--schedule", type=Path, required=True)
    parser.add_argument("--now", type=datetime.fromisoformat, required=True)
    parser.add_argument("--duration", type=duration_minutes, default="24", metavar="HOURS")
    parser.add_argument("--mount", type=Path, required=True)
    parser.add_argument("--backup", type=Path, help="Root directory for backup destinations")
    args = parser.parse_args()

    with args.schedule.open(encoding="utf-8") as schedule_file:
        # Preserve wall-clock times and timestamps as written in the YAML.
        schedule = yaml.load(schedule_file, Loader=yaml.BaseLoader)
    timezone_name = schedule.get("timezone", "UTC")
    timezone = ZoneInfo(timezone_name)
    jobs = schedule["jobs"]

    now = args.now if args.now.tzinfo is not None else args.now.replace(tzinfo=timezone)
    start = utc_minute(now)
    end = start + timedelta(minutes=args.duration)
    now_local = start.astimezone(timezone).isoformat(timespec="seconds")
    if now_local.endswith("+00:00"):
        now_local = now_local.removesuffix("+00:00") + "Z"
    mount = args.mount.resolve()
    backup = args.backup.resolve() if args.backup is not None else None
    jobs = [(job, job_destination(job, backup)) for job in sorted(jobs, key=lambda job: job["id"])]
    backup_directories = {directory for _, directory in jobs if directory is not None}

    emit("SCHEDULE_PARSED", timezone=timezone_name, jobs_total=len(jobs))
    for job, destination in jobs:
        if job.get("enabled", "true").lower() == "false":
            continue
        when = job["when"]
        if is_due(when, timezone, start, end):
            emit("JOB_ELIGIBLE", job_id=job["id"], kind=when["kind"], now_local=now_local)
            run_job(job, mount, now_local, destination, backup_directories)


if __name__ == "__main__":
    main()
