import argparse
import fnmatch
import hashlib
import json
import os
import re
import tarfile
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from fractions import Fraction
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryFile
from zoneinfo import ZoneInfo

from ruamel.yaml import YAML


WEEKDAYS = {name: index for index, name in enumerate(
    ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
)}
GLOB_TOKENS = re.compile(r"(?<![^/])\*{2,}/|\*+|\?|\[!?]?[^\]]*\]|.", re.DOTALL)
DEFAULT_MAX_PACK_BYTES = 1024 * 1024
PACK_NAME = re.compile(r"pack-([1-9][0-9]*)\.tar")
READ_SIZE = 1024 * 1024


def emit(event, **fields):
    print(json.dumps({"event": event, **fields}, separators=(",", ":")))


def trigger_in_window(local_time, zone, start, end):
    # A repeated local minute can have two UTC instants. A skipped one has none.
    for fold in (0, 1):
        instant = local_time.replace(tzinfo=zone, fold=fold).astimezone(timezone.utc)
        if start <= instant <= end and instant.astimezone(zone).replace(tzinfo=None) == local_time:
            return True
    return False


def is_due(when, zone, start, end):
    kind = when["kind"]
    at = when["at"]
    if kind == "once":
        local_time = at if isinstance(at, datetime) else datetime.fromisoformat(at)
        return trigger_in_window(local_time.replace(second=0, microsecond=0), zone, start, end)

    at = time.fromisoformat(at).replace(second=0, microsecond=0)
    weekdays = {WEEKDAYS[day.lower()] for day in when["days"]} if kind == "weekly" else range(7)
    # Local dates can be a day ahead of or behind the corresponding UTC date.
    first_day = max(date.min.toordinal(), start.date().toordinal() - 1)
    last_day = min(date.max.toordinal(), end.date().toordinal() + 1)
    for ordinal in range(first_day, last_day + 1):
        day = date.fromordinal(ordinal)
        if day.weekday() in weekdays and trigger_in_window(datetime.combine(day, at), zone, start, end):
            return True
    return False


def compile_glob(pattern):
    parts = []
    for match in GLOB_TOKENS.finditer(pattern):
        token = match[0]
        if token == "*":
            parts.append("[^/]*")
        elif token.startswith("*"):
            parts.append("(?:[^/]+/)*" if token.endswith("/") else ".*")
        elif token == "?":
            parts.append("[^/]")
        elif len(token) > 1 and token.startswith("["):
            # Reuse fnmatch's character class syntax without its end anchor.
            character_class = fnmatch.translate(token)[:-2]
            parts.append(f"(?!/){character_class}")
        else:
            parts.append(re.escape(token))
    return re.compile("".join(parts), re.DOTALL)


def checksum_stream(stream, copy_to=None):
    digest = hashlib.sha256()
    size = 0
    while chunk := stream.read(READ_SIZE):
        digest.update(chunk)
        size += len(chunk)
        if copy_to is not None:
            copy_to.write(chunk)
    return size, f"sha256:{digest.hexdigest()}"


def job_destination(job, backup_root):
    job_id = job["id"]
    uri = job.get("destination")
    if not isinstance(uri, str) or not uri.startswith("backup://"):
        raise ValueError(f"Job {job_id!r} requires a backup:// destination")
    relative = Path(uri.removeprefix("backup://").lstrip("/"))
    if not isinstance(job_id, str) or job_id in ("", ".", "..") or Path(job_id).name != job_id:
        raise ValueError(f"Invalid job ID for a backup directory: {job_id!r}")
    if ".." in relative.parts:
        raise ValueError(f"Invalid backup path for job {job_id!r}: {uri!r}")
    if backup_root is None:
        return None
    destination = (backup_root / relative / job_id).resolve()
    if destination == backup_root or not destination.is_relative_to(backup_root):
        raise ValueError(f"Invalid backup path for job {job_id!r}: {uri!r}")
    return destination


def file_paths(root, omit=None):
    for directory, subdirectories, filenames in os.walk(root):
        directory = Path(directory)
        if omit is not None and directory == omit.parent and omit.name in subdirectories:
            subdirectories.remove(omit.name)
        for filename in filenames:
            path = directory / filename
            if path.is_file():
                yield path


def load_destination_state(destination):
    state = {}
    if destination is not None:
        for path in file_paths(destination):
            if not path.is_symlink() and path.suffix != ".tar":
                with path.open("rb") as stream:
                    _, checksum = checksum_stream(stream)
                state[path.relative_to(destination).as_posix()] = checksum
    return state


@contextmanager
def backup_output(destination, path):
    if destination is None:
        yield None
        return

    target = destination / path
    parent = target.parent.resolve()
    if not parent.is_relative_to(destination):
        raise ValueError(f"Backup path leaves the job destination: {path!r}")
    parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            yield stream
            stream.close()
            temporary.replace(parent / target.name)
        finally:
            temporary.unlink(missing_ok=True)


@dataclass
class LoadedPack:
    checksum: str
    size: int
    files_total: int
    files: dict[str, tuple[int, str]]


def load_packs(destination, job_id):
    paths = {}
    if destination is not None and destination.is_dir():
        for path in destination.iterdir():
            match = PACK_NAME.fullmatch(path.name)
            if match and not path.is_symlink() and path.is_file():
                paths[int(match[1])] = path

    packs = {}
    for pack_id, path in sorted(paths.items()):
        files = {}
        size = files_total = 0
        with path.open("rb") as stream:
            _, checksum = checksum_stream(stream)
            stream.seek(0)
            with tarfile.open(fileobj=stream, mode="r:") as archive:
                for entry in archive:
                    if entry.isfile():
                        with archive.extractfile(entry) as member:
                            file_size, file_hash = checksum_stream(member)
                        files[entry.name] = (file_size, file_hash)
                        size += file_size
                        files_total += 1
        packs[pack_id] = LoadedPack(checksum, size, files_total, files)
        emit("PACK_LOADED", job_id=job_id, name=path.name, files_total=files_total,
             checksum=checksum)
    return packs


class HashingReader:
    def __init__(self, stream):
        self.stream = stream
        self.digest = hashlib.sha256()

    def read(self, size):
        chunk = self.stream.read(size)
        self.digest.update(chunk)
        return chunk

    def checksum(self):
        return f"sha256:{self.digest.hexdigest()}"


class PackWriter:
    def __init__(self, output, destination, job_id, timestamp, max_bytes, existing):
        self.output = output
        self.destination = destination
        self.job_id = job_id
        self.timestamp = timestamp
        self.max_bytes = max_bytes
        self.existing = existing
        self.archive = None
        self.size = 0
        self.files_total = 0
        self.matches = 0
        self.packs = 0
        self.skipped = 0

    def unchanged(self, previous):
        return previous is not None and self.files_total == self.matches == previous.files_total

    def add(self, path, stream):
        size = os.fstat(stream.fileno()).st_size
        overflows = self.archive is not None and self.size + size > self.max_bytes
        # Report a reused pack with its final skipped file. Preserve the existing
        # selection-before-rollover order when the next file triggers a write.
        closes_unchanged = overflows and self.unchanged(self.existing.get(self.packs + 1))
        if closes_unchanged:
            self.finish()
        emit("FILE_SELECTED", job_id=self.job_id, path=path)
        if overflows and not closes_unchanged:
            self.finish()
        if self.archive is None:
            self.output.seek(0)
            self.output.truncate()
            self.archive = tarfile.open(fileobj=self.output, mode="w", format=tarfile.GNU_FORMAT)

        entry = tarfile.TarInfo(path)
        entry.size = size
        entry.mtime = entry.uid = entry.gid = 0
        entry.mode = 0o644
        entry.uname = entry.gname = ""

        pack_id = self.packs + 1
        previous = self.existing.get(pack_id)
        old_file = previous.files.get(path) if previous is not None else None
        reader = HashingReader(stream) if old_file is not None and old_file[0] == size else None
        self.archive.addfile(entry, reader if reader is not None else stream)
        self.size += size
        self.files_total += 1
        if reader is not None and (checksum := reader.checksum()) == old_file[1]:
            self.matches += 1
            self.skipped += 1
            emit("PACK_SKIP_UNCHANGED", job_id=self.job_id, pack_id=pack_id,
                 path=path, size=size, hash=checksum)
        else:
            emit("FILE_PACKED", job_id=self.job_id, path=path, size=size, pack_id=pack_id)
        if size > self.max_bytes:
            self.finish()
        return size

    def finish(self):
        if self.archive is None:
            return
        self.archive.close()
        self.packs += 1
        name = f"pack-{self.packs}.tar"
        previous = self.existing.get(self.packs)
        if self.unchanged(previous):
            emit("PACK_UNCHANGED", job_id=self.job_id, name=name, checksum=previous.checksum)
        else:
            self.output.seek(0)
            with backup_output(self.destination, name) as backup:
                tar_size, checksum = checksum_stream(self.output, copy_to=backup)
            fields = dict(job_id=self.job_id, name=name, size=self.size, timestamp=self.timestamp,
                          checksum=checksum, tar_size=tar_size)
            if previous is None:
                emit("PACK_CREATED", **fields)
            else:
                emit("PACK_UPDATED", **fields, old_size=previous.size, old_checksum=previous.checksum)
        self.archive = None
        self.size = 0
        self.files_total = 0
        self.matches = 0

    def complete(self):
        self.finish()
        for pack_id in self.existing:
            if pack_id > self.packs:
                (self.destination / f"pack-{pack_id}.tar").unlink(missing_ok=True)


def run_job(job, mount, now_local, backup_root, destination):
    job_id = job["id"]
    source_uri = job.get("source", "mount://")
    scheme, separator, source_path = source_uri.partition("://")
    source = (mount / source_path.lstrip("/")).resolve()
    if scheme != "mount" or not separator or not source.is_relative_to(mount):
        raise ValueError(f"Invalid source for job {job_id!r}: {source_uri!r}")

    rules = [(pattern, compile_glob(pattern)) for pattern in job.get("exclude", [])]
    strategy = job.get("strategy")
    kind = strategy["kind"] if strategy is not None else None
    if strategy is not None and kind not in ("full", "pack", "verify"):
        raise ValueError(f"Invalid strategy for job {job_id!r}: {kind!r}")

    emit("JOB_STARTED", job_id=job_id, exclude_count=len(rules))
    dest_state = {} if kind == "pack" else load_destination_state(destination)
    if dest_state:
        emit("DEST_STATE_LOADED", job_id=job_id, files_total=len(dest_state))
    if kind is not None:
        emit("STRATEGY_SELECTED", job_id=job_id, kind=kind)
    existing_packs = load_packs(destination, job_id) if kind == "pack" else {}

    omit = destination
    if backup_root is not None and backup_root != source and backup_root.is_relative_to(source):
        omit = backup_root
    paths = sorted(path.relative_to(source).as_posix() for path in file_paths(source, omit))

    selected = excluded = skipped = total_size = 0
    totals = {}
    with (TemporaryFile() if kind == "pack" else nullcontext()) as output:
        pack = None
        if output is not None:
            max_bytes = strategy.get("options", {}).get("max_pack_bytes", DEFAULT_MAX_PACK_BYTES)
            pack = PackWriter(output, destination, job_id, now_local, max_bytes, existing_packs)

        for path in paths:
            pattern = next((pattern for pattern, matcher in rules if matcher.fullmatch(path)), None)
            if pattern is not None:
                excluded += 1
                emit("FILE_EXCLUDED", job_id=job_id, path=path, pattern=pattern)
                continue

            selected += 1
            if pack is not None:
                with (source / path).open("rb") as stream:
                    total_size += pack.add(path, stream)
                continue

            emit("FILE_SELECTED", job_id=job_id, path=path)
            previous_checksum = dest_state.get(path)
            if kind is None and previous_checksum is None:
                continue
            with (source / path).open("rb") as stream:
                if previous_checksum is not None or kind == "verify":
                    size, checksum = checksum_stream(stream)
                    if checksum == previous_checksum:
                        skipped += 1
                        emit("FILE_SKIPPED_UNCHANGED", job_id=job_id, path=path, hash=checksum)
                        continue
                if kind == "full":
                    if previous_checksum is not None:
                        stream.seek(0)
                    with backup_output(destination, path) as backup:
                        size, checksum = checksum_stream(stream, copy_to=backup)
                    emit("FILE_BACKED_UP", job_id=job_id, path=path, size=size, checksum=checksum)
                elif kind == "verify":
                    emit("FILE_VERIFIED", job_id=job_id, path=path, size=size, checksum=checksum)
                else:
                    continue
            total_size += size

        if pack is not None:
            pack.complete()
            totals["packs"] = pack.packs
            skipped = pack.skipped
    if kind is not None:
        totals["total_size"] = total_size
    if kind in ("full", "verify") or dest_state or existing_packs:
        totals.update(files_skipped_unchanged=skipped, dest_state_files=len(dest_state))
    emit("JOB_COMPLETED", job_id=job_id, selected=selected, excluded=excluded, **totals)


def main():
    parser = argparse.ArgumentParser(description="Run scheduled backups and emit JSON Lines.")
    parser.add_argument("--schedule", type=Path, required=True)
    parser.add_argument("--now", required=True)
    parser.add_argument("--duration", default="24", help="Simulation duration in hours (default: 24)")
    parser.add_argument("--mount", type=Path, required=True)
    parser.add_argument("--backup", type=Path, help="Root directory for backup:// destinations")
    args = parser.parse_args()

    with args.schedule.open(encoding="utf-8") as schedule_file:
        schedule = YAML(typ="safe").load(schedule_file)
    zone_name = schedule.get("timezone", "UTC")
    zone = ZoneInfo(zone_name)
    try:
        now_text = args.now
        if now_text.endswith(("Z", "z")):
            now_text = now_text[:-1] + "+00:00"
        now = datetime.fromisoformat(now_text)
        if now.tzinfo is None:
            now = now.replace(tzinfo=zone)
        local_now = now.astimezone(zone).replace(second=0, microsecond=0)
        start = local_now.astimezone(timezone.utc)
        duration = Fraction(args.duration)
        if duration < 0:
            raise ValueError("--duration must be nonnegative")
        end = start + timedelta(microseconds=int(duration * 3_600_000_000))
    except (ValueError, ZeroDivisionError, OverflowError) as error:
        parser.error(str(error))

    jobs = schedule["jobs"]
    mount = args.mount.resolve()
    backup_root = args.backup.resolve() if args.backup is not None else None
    try:
        destinations = [job_destination(job, backup_root) for job in jobs]
    except ValueError as error:
        parser.error(str(error))
    # ISO date and time use 19 characters, followed by the six-character offset.
    now_local = local_now.isoformat(timespec="seconds")[:25]
    if now_local.endswith("+00:00"):
        now_local = now_local[:-6] + "Z"

    emit("SCHEDULE_PARSED", timezone=zone_name, jobs_total=len(jobs))
    for job, destination in sorted(zip(jobs, destinations), key=lambda entry: entry[0]["id"]):
        if job.get("enabled", True) and is_due(job["when"], zone, start, end):
            emit("JOB_ELIGIBLE", job_id=job["id"], kind=job["when"]["kind"], now_local=now_local)
            run_job(job, mount, now_local, backup_root, destination)


if __name__ == "__main__":
    main()
