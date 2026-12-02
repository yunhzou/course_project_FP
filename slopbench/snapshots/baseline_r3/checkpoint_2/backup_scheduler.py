import argparse
import fnmatch
import hashlib
import json
import os
import re
import tarfile
from contextlib import nullcontext
from datetime import date, datetime, time, timedelta, timezone
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryFile
from zoneinfo import ZoneInfo

from ruamel.yaml import YAML


WEEKDAYS = {name: index for index, name in enumerate(
    ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
)}
GLOB_TOKENS = re.compile(r"(?<![^/])\*{2,}/|\*+|\?|\[!?]?[^\]]*\]|.", re.DOTALL)
DEFAULT_MAX_PACK_BYTES = 1024 * 1024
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


class PackWriter:
    def __init__(self, output, job_id, timestamp, max_bytes):
        self.output = output
        self.job_id = job_id
        self.timestamp = timestamp
        self.max_bytes = max_bytes
        self.archive = None
        self.size = 0
        self.packs = 0

    def add(self, path, stream):
        size = os.fstat(stream.fileno()).st_size
        if self.archive is not None and self.size + size > self.max_bytes:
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
        self.archive.addfile(entry, stream)
        self.size += size
        emit("FILE_PACKED", job_id=self.job_id, path=path, size=size, pack_id=self.packs + 1)
        if size > self.max_bytes:
            self.finish()
        return size

    def finish(self):
        if self.archive is None:
            return
        self.archive.close()
        self.output.seek(0)
        tar_size, checksum = checksum_stream(self.output)
        self.packs += 1
        emit("PACK_CREATED", job_id=self.job_id, name=f"pack-{self.packs}.tar", size=self.size,
             timestamp=self.timestamp, checksum=checksum, tar_size=tar_size)
        self.archive = None
        self.size = 0


def run_job(job, mount, now_local):
    job_id = job["id"]
    source_uri = job.get("source", "mount://")
    scheme, separator, source_path = source_uri.partition("://")
    source = (mount / source_path.lstrip("/")).resolve()
    if scheme != "mount" or not separator or not source.is_relative_to(mount):
        raise ValueError(f"Invalid source for job {job_id!r}: {source_uri!r}")

    rules = [(pattern, compile_glob(pattern)) for pattern in job.get("exclude", [])]
    strategy = job.get("strategy")
    emit("JOB_STARTED", job_id=job_id, exclude_count=len(rules))
    kind = None
    if strategy is not None:
        kind = strategy["kind"]
        if kind not in ("full", "pack", "verify"):
            raise ValueError(f"Invalid strategy for job {job_id!r}: {kind!r}")
        emit("STRATEGY_SELECTED", job_id=job_id, kind=kind)
    paths = []
    for directory, _, filenames in os.walk(source):
        for filename in filenames:
            path = Path(directory) / filename
            if path.is_file():
                paths.append(path.relative_to(source).as_posix())

    selected = excluded = total_size = 0
    totals = {}
    with (TemporaryFile() if kind == "pack" else nullcontext()) as output:
        pack = None
        if output is not None:
            max_bytes = strategy.get("options", {}).get("max_pack_bytes", DEFAULT_MAX_PACK_BYTES)
            pack = PackWriter(output, job_id, now_local, max_bytes)

        for path in sorted(paths):
            pattern = next((pattern for pattern, matcher in rules if matcher.fullmatch(path)), None)
            if pattern is not None:
                excluded += 1
                emit("FILE_EXCLUDED", job_id=job_id, path=path, pattern=pattern)
                continue

            selected += 1
            emit("FILE_SELECTED", job_id=job_id, path=path)
            if kind is None:
                continue
            with (source / path).open("rb") as stream:
                if pack is not None:
                    size = pack.add(path, stream)
                else:
                    with (TemporaryFile() if kind == "full" else nullcontext()) as backup:
                        size, checksum = checksum_stream(stream, copy_to=backup)
                    event = "FILE_BACKED_UP" if kind == "full" else "FILE_VERIFIED"
                    emit(event, job_id=job_id, path=path, size=size, checksum=checksum)
            total_size += size

        if pack is not None:
            pack.finish()
            totals["packs"] = pack.packs
    if kind is not None:
        totals["total_size"] = total_size
    emit("JOB_COMPLETED", job_id=job_id, selected=selected, excluded=excluded, **totals)


def main():
    parser = argparse.ArgumentParser(description="Simulate scheduled backups and emit JSON Lines.")
    parser.add_argument("--schedule", type=Path, required=True)
    parser.add_argument("--now", required=True)
    parser.add_argument("--duration", default="24", help="Simulation duration in hours (default: 24)")
    parser.add_argument("--mount", type=Path, required=True)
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
    # ISO date and time use 19 characters, followed by the six-character offset.
    now_local = local_now.isoformat(timespec="seconds")[:25]
    if now_local.endswith("+00:00"):
        now_local = now_local[:-6] + "Z"

    emit("SCHEDULE_PARSED", timezone=zone_name, jobs_total=len(jobs))
    for job in sorted(jobs, key=lambda job: job["id"]):
        if job.get("enabled", True) and is_due(job["when"], zone, start, end):
            emit("JOB_ELIGIBLE", job_id=job["id"], kind=job["when"]["kind"], now_local=now_local)
            run_job(job, mount, now_local)


if __name__ == "__main__":
    main()
