"""Run jobs from a YAML backup schedule and emit JSON Lines events."""

import argparse
import hashlib
import json
import os
import re
import shutil
import tarfile
from contextlib import ExitStack, contextmanager
from datetime import date, datetime, time, timedelta, timezone
from fnmatch import translate as translate_fnmatch
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryFile
from zoneinfo import ZoneInfo

import yaml


UTC = timezone.utc
DEFAULT_MAX_PACK_BYTES = 1048576
WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
GLOB_TOKENS = re.compile(r"\*{2,}/?|\*|\?|\[!?\]?[^]]*\]|.", re.DOTALL)


def emit(event, **fields):
    print(json.dumps({"event": event, **fields}, separators=(",", ":")))


def in_window(local_trigger, zone, start, end):
    # Check both folds so a repeated local time can match either occurrence.
    for fold in (0, 1):
        trigger = local_trigger.replace(tzinfo=zone, fold=fold).astimezone(UTC)
        if start <= trigger <= end:
            # A local time in a daylight saving gap will not round-trip.
            if trigger.astimezone(zone).replace(tzinfo=None) == local_trigger:
                return True
    return False


def is_due(when, zone, start, end):
    kind = when["kind"]
    if kind == "once":
        local_trigger = datetime.fromisoformat(when["at"]).replace(second=0, microsecond=0)
        if local_trigger.tzinfo is not None:
            raise ValueError("a once trigger must be a local timestamp without a UTC offset")
        return in_window(local_trigger, zone, start, end)

    if kind not in ("daily", "weekly"):
        raise ValueError(f"unknown schedule kind {kind!r}")
    trigger_time = time.fromisoformat(when["at"]).replace(second=0, microsecond=0)
    days = {WEEKDAYS.index(day.lower()) for day in when["days"]} if kind == "weekly" else range(7)

    # A local date can differ from its UTC date by at most one day.
    first_day = max(date.min.toordinal(), start.date().toordinal() - 1)
    last_day = min(date.max.toordinal(), end.date().toordinal() + 1)
    for day in range(first_day, last_day + 1):
        local_date = date.fromordinal(day)
        if local_date.weekday() in days:
            local_trigger = datetime.combine(local_date, trigger_time)
            if in_window(local_trigger, zone, start, end):
                return True
    return False


def compile_glob(pattern):
    regex = []
    for match in GLOB_TOKENS.finditer(pattern):
        token = match.group()
        if token == "*":
            regex.append("[^/]*")
        elif token == "?":
            regex.append("[^/]")
        elif token.startswith("**"):
            if token.endswith("/"):
                at_segment_start = match.start() == 0 or pattern[match.start() - 1] == "/"
                regex.append("(?:.*/)?" if at_segment_start else ".*/")
            else:
                regex.append(".*")
        elif token.startswith("[") and len(token) > 1:
            # Reuse shell-style character classes, but keep them within a path segment.
            char_class = translate_fnmatch(token).removesuffix(r"\Z").removesuffix(r"\z")
            regex.append("(?!/)" + char_class)
        else:
            regex.append(re.escape(token))
    return re.compile("".join(regex), re.DOTALL)


def process_file(path, sink=None):
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as file:
        while chunk := file.read(1024 * 1024):
            if sink is not None:
                sink.write(chunk)
            digest.update(chunk)
            size += len(chunk)
    return size, f"sha256:{digest.hexdigest()}"


def job_destination(job, backup):
    job_id = job["id"]
    uri = job.get("destination")
    if not isinstance(uri, str) or not uri.startswith("backup://"):
        raise ValueError(f"job {job_id!r} must specify a backup:// destination")

    relative = Path(uri.removeprefix("backup://"))
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError(f"destination for job {job_id!r} must be within the backup directory")
    if job_id in ("", ".", "..") or Path(job_id).name != job_id:
        raise ValueError(f"invalid job ID {job_id!r}")
    if backup is None:
        return None

    destination = (backup / relative / job_id).resolve()
    if not destination.is_relative_to(backup) or destination == backup:
        raise ValueError(f"destination for job {job_id!r} must be within the backup directory")
    return destination


def load_destination_state(destination):
    if destination is None:
        return {}
    return {
        path.relative_to(destination).as_posix(): process_file(path)[1]
        for path in destination.rglob("*")
        if path.suffix != ".tar" and not path.is_symlink() and path.is_file()
    }


@contextmanager
def backup_file(destination, path):
    target = destination / path
    parent = target.parent.resolve()
    if not parent.is_relative_to(destination):
        raise ValueError(f"backup path {path!r} must be within the job destination")
    parent.mkdir(parents=True, exist_ok=True)
    temp_path = None
    try:
        with NamedTemporaryFile(dir=parent, delete=False) as sink:
            temp_path = Path(sink.name)
            yield sink
        temp_path.replace(parent / target.name)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


class PackWriter:
    def __init__(self, stream, job_id, timestamp, max_bytes, destination):
        self.stream = stream
        self.job_id = job_id
        self.timestamp = timestamp
        self.max_bytes = max_bytes
        self.destination = destination
        self.archive = None
        self.size = 0
        self.packs = 0

    def add(self, path, file_path):
        with file_path.open("rb") as file:
            size = os.fstat(file.fileno()).st_size
            if self.archive is not None and self.size + size > self.max_bytes:
                self.finish()
            if self.archive is None:
                self.archive = tarfile.open(fileobj=self.stream, mode="w", format=tarfile.GNU_FORMAT)

            entry = tarfile.TarInfo(path)
            entry.size = size
            entry.mtime = 0
            entry.mode = 0o644
            entry.uid = entry.gid = 0
            entry.uname = entry.gname = ""
            self.archive.addfile(entry, file)

        self.size += size
        emit("FILE_PACKED", job_id=self.job_id, path=path, size=size, pack_id=self.packs + 1)
        if size > self.max_bytes:
            self.finish()
        return size

    def finish(self):
        if self.archive is None:
            return
        self.archive.close()
        tar_size = self.stream.tell()
        self.stream.seek(0)
        checksum = hashlib.file_digest(self.stream, "sha256").hexdigest()
        name = f"pack-{self.packs + 1}.tar"
        if self.destination is not None:
            self.stream.seek(0)
            with backup_file(self.destination, name) as sink:
                shutil.copyfileobj(self.stream, sink)
        self.packs += 1
        emit("PACK_CREATED", job_id=self.job_id, name=name, size=self.size,
             timestamp=self.timestamp, checksum=f"sha256:{checksum}", tar_size=tar_size)
        self.stream.seek(0)
        self.stream.truncate()
        self.archive = None
        self.size = 0


def run_job(job, mount, now_local, backup, destination):
    job_id = job["id"]
    prefix = "mount://"
    source_uri = job.get("source", prefix)
    if not source_uri.startswith(prefix):
        raise ValueError(f"job {job_id!r} must use a mount:// source")
    source = (mount / source_uri.removeprefix(prefix)).resolve()
    if not source.is_relative_to(mount):
        raise ValueError(f"source for job {job_id!r} must be within the mount")

    patterns = [(pattern, compile_glob(pattern)) for pattern in job.get("exclude", [])]
    emit("JOB_STARTED", job_id=job_id, exclude_count=len(patterns))
    kind = None
    if "strategy" in job:
        strategy = job["strategy"]
        if not isinstance(strategy, dict) or strategy.get("kind") not in ("full", "pack", "verify"):
            raise ValueError(f"job {job_id!r} must specify a full, pack, or verify strategy")
        kind = strategy["kind"]

    if destination is not None and source.is_relative_to(destination):
        raise ValueError(f"destination for job {job_id!r} must not contain its source")

    dest_state = {} if kind == "pack" else load_destination_state(destination)
    if dest_state:
        emit("DEST_STATE_LOADED", job_id=job_id, files_total=len(dest_state))
    if kind is not None:
        emit("STRATEGY_SELECTED", job_id=job_id, kind=kind)

    backup_subtree = destination
    if backup is not None and backup != source and backup.is_relative_to(source):
        backup_subtree = backup
    paths = sorted(
        path.relative_to(source).as_posix()
        for path in source.rglob("*")
        if (backup_subtree is None or not path.is_relative_to(backup_subtree)) and path.is_file()
    )
    selected = excluded = total_size = skipped_unchanged = 0
    totals = {}
    with ExitStack() as resources:
        pack = None
        if kind == "pack":
            options = strategy.get("options", {})
            if not isinstance(options, dict):
                raise ValueError("pack strategy options must be a mapping")
            max_bytes = int(options.get("max_pack_bytes", DEFAULT_MAX_PACK_BYTES))
            if max_bytes < 0:
                raise ValueError("max_pack_bytes must be nonnegative")
            stream = resources.enter_context(TemporaryFile())
            pack = PackWriter(stream, job_id, now_local, max_bytes, destination)

        for path in paths:
            for pattern, compiled in patterns:
                if compiled.fullmatch(path):
                    emit("FILE_EXCLUDED", job_id=job_id, path=path, pattern=pattern)
                    excluded += 1
                    break
            else:
                emit("FILE_SELECTED", job_id=job_id, path=path)
                selected += 1
                file_path = source / path
                if pack is not None:
                    total_size += pack.add(path, file_path)
                    continue

                previous_checksum = dest_state.get(path)
                if previous_checksum is not None:
                    size, checksum = process_file(file_path)
                    if checksum == previous_checksum:
                        emit("FILE_SKIPPED_UNCHANGED", job_id=job_id, path=path, hash=checksum)
                        skipped_unchanged += 1
                        continue

                if kind is None:
                    continue
                if kind == "full" and destination is not None:
                    with backup_file(destination, path) as sink:
                        size, checksum = process_file(file_path, sink)
                elif previous_checksum is None:
                    size, checksum = process_file(file_path)
                event = "FILE_BACKED_UP" if kind == "full" else "FILE_VERIFIED"
                emit(event, job_id=job_id, path=path, size=size, checksum=checksum)
                total_size += size

        if pack is not None:
            pack.finish()
            totals["packs"] = pack.packs
        if kind is not None:
            totals["total_size"] = total_size
        if kind in ("full", "verify") or dest_state:
            totals["files_skipped_unchanged"] = skipped_unchanged
            totals["dest_state_files"] = len(dest_state)

    emit("JOB_COMPLETED", job_id=job_id, selected=selected, excluded=excluded, **totals)


def run_schedule(args):
    with args.schedule.open(encoding="utf-8") as schedule_file:
        # Keep YAML scalars as written, including unquoted HH:MM and ISO timestamps.
        schedule = yaml.load(schedule_file, Loader=yaml.BaseLoader)

    zone_name = schedule.get("timezone", "UTC")
    zone = ZoneInfo(zone_name)
    jobs = schedule["jobs"]

    now_text = args.now[:-1] + "+00:00" if args.now.endswith("Z") else args.now
    now = datetime.fromisoformat(now_text).replace(second=0, microsecond=0)
    if now.tzinfo is None:
        now = now.replace(tzinfo=zone)
    start = now.astimezone(UTC)
    if args.duration < 0:
        raise ValueError("duration must be nonnegative")
    end = start + timedelta(hours=args.duration)
    now_local = start.astimezone(zone).isoformat(timespec="seconds")
    if now_local.endswith("+00:00"):
        now_local = now_local.removesuffix("+00:00") + "Z"

    emit("SCHEDULE_PARSED", timezone=zone_name, jobs_total=len(jobs))
    mount = args.mount.resolve()
    backup = args.backup.resolve() if args.backup is not None else None
    scheduled_jobs = [(job, job_destination(job, backup)) for job in jobs]
    for job, destination in sorted(scheduled_jobs, key=lambda item: item[0]["id"]):
        if job.get("enabled", "true").lower() == "false":
            continue
        when = job["when"]
        if is_due(when, zone, start, end):
            emit("JOB_ELIGIBLE", job_id=job["id"], kind=when["kind"], now_local=now_local)
            run_job(job, mount, now_local, backup, destination)


def main():
    parser = argparse.ArgumentParser(description="Run scheduled backups and emit JSON Lines events.")
    parser.add_argument("--schedule", required=True, type=Path)
    parser.add_argument("--now", required=True)
    parser.add_argument("--duration", type=float, default=24, help="Simulation window in hours")
    parser.add_argument("--mount", required=True, type=Path)
    parser.add_argument("--backup", type=Path, help="Root directory for backup destinations")
    try:
        run_schedule(parser.parse_args())
    except (KeyError, OSError, OverflowError, ValueError, yaml.YAMLError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
