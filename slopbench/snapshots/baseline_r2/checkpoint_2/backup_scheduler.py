import argparse
from contextlib import ExitStack, nullcontext
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from fnmatch import translate as translate_component
import hashlib
import json
import os
from pathlib import Path
import re
import tarfile
from tempfile import TemporaryDirectory, TemporaryFile
from zoneinfo import ZoneInfo

import yaml


WEEKDAYS = {day: index for index, day in enumerate(
    ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
)}
CHARACTER_CLASS = re.compile(r"\[!?\]?[^\]]*\]")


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


def read_file(path, *, backup):
    size = 0
    digest = hashlib.sha256()
    with path.open("rb") as source, (TemporaryFile() if backup else nullcontext()) as copy:
        while chunk := source.read(1024 * 1024):
            if copy is not None:
                copy.write(chunk)
            digest.update(chunk)
            size += len(chunk)
    return size, f"sha256:{digest.hexdigest()}"


class PackWriter:
    def __init__(self, directory, job_id, timestamp, limit):
        self.directory = directory
        self.job_id = job_id
        self.timestamp = timestamp
        self.limit = limit
        self.count = 0
        self.size = 0
        self.archive = None

    def add(self, path, relative_path):
        with path.open("rb") as source:
            size = os.fstat(source.fileno()).st_size
            if self.archive is not None and self.size + size > self.limit:
                self.finish()
            if self.archive is None:
                archive_path = self.directory / f"pack-{self.count + 1}.tar"
                self.archive = tarfile.open(archive_path, mode="w", format=tarfile.GNU_FORMAT)

            entry = tarfile.TarInfo(relative_path)
            entry.size = size
            entry.mtime = entry.uid = entry.gid = 0
            entry.mode = 0o644
            entry.uname = entry.gname = ""
            self.archive.addfile(entry, source)
            self.size += size
            emit("FILE_PACKED", job_id=self.job_id, path=relative_path, size=size, pack_id=self.count + 1)
            if size > self.limit:
                self.finish()
        return size

    def finish(self):
        if self.archive is None:
            return
        path = Path(self.archive.name)
        self.close()
        with path.open("rb") as stream:
            tar_size = os.fstat(stream.fileno()).st_size
            checksum = hashlib.file_digest(stream, "sha256").hexdigest()
        path.unlink()
        self.count += 1
        emit("PACK_CREATED", job_id=self.job_id, name=path.name,
             size=self.size, timestamp=self.timestamp, checksum=f"sha256:{checksum}", tar_size=tar_size)
        self.size = 0

    def close(self):
        if self.archive is not None:
            self.archive.close()
            self.archive = None


def run_job(job, mount, now_local):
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
    kind = None
    if strategy is not None:
        kind = strategy["kind"]
        if kind not in {"full", "pack", "verify"}:
            raise ValueError(f"Unknown strategy kind: {kind}")
        emit("STRATEGY_SELECTED", job_id=job_id, kind=kind)

    paths = []
    for directory, _, filenames in os.walk(root):
        for filename in filenames:
            path = Path(directory, filename)
            if path.is_file():
                paths.append(path.relative_to(root).as_posix())

    selected = excluded = total_size = 0
    summary = {}
    with ExitStack() as stack:
        pack = None
        if kind == "pack":
            limit = int(strategy.get("options", {}).get("max_pack_bytes", 1048576))
            directory = Path(stack.enter_context(TemporaryDirectory()))
            pack = PackWriter(directory, job_id, now_local, limit)
            stack.callback(pack.close)

        for path in sorted(paths):
            for pattern, rule in rules:
                if rule.fullmatch(path):
                    emit("FILE_EXCLUDED", job_id=job_id, path=path, pattern=pattern)
                    excluded += 1
                    break
            else:
                emit("FILE_SELECTED", job_id=job_id, path=path)
                selected += 1
                if pack is not None:
                    total_size += pack.add(root / path, path)
                elif kind is not None:
                    size, checksum = read_file(root / path, backup=kind == "full")
                    event = "FILE_BACKED_UP" if kind == "full" else "FILE_VERIFIED"
                    emit(event, job_id=job_id, path=path, size=size, checksum=checksum)
                    total_size += size

        if pack is not None:
            pack.finish()
            summary["packs"] = pack.count
        if kind is not None:
            summary["total_size"] = total_size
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
    parser = argparse.ArgumentParser(description="Simulate scheduled backups and emit JSON Lines.")
    parser.add_argument("--schedule", type=Path, required=True)
    parser.add_argument("--now", type=datetime.fromisoformat, required=True)
    parser.add_argument("--duration", type=duration_minutes, default="24", metavar="HOURS")
    parser.add_argument("--mount", type=Path, required=True)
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

    emit("SCHEDULE_PARSED", timezone=timezone_name, jobs_total=len(jobs))
    for job in sorted(jobs, key=lambda job: job["id"]):
        if job.get("enabled", "true").lower() == "false":
            continue
        when = job["when"]
        if is_due(when, timezone, start, end):
            emit("JOB_ELIGIBLE", job_id=job["id"], kind=when["kind"], now_local=now_local)
            run_job(job, mount, now_local)


if __name__ == "__main__":
    main()
