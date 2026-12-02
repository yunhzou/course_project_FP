"""Run scheduled backups and write their event history to stdout."""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import io
import json
import re
import sys
import tarfile
import tempfile
from collections.abc import Callable, Iterable, Iterator
from dataclasses import asdict, dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation, localcontext
from enum import IntEnum, StrEnum
from pathlib import Path, PurePosixPath
from types import MappingProxyType
from typing import ClassVar
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml


@dataclass(frozen=True)
class InputError:
    message: str


class Kind(StrEnum):
    DAILY = "daily"
    WEEKLY = "weekly"
    ONCE = "once"


class Weekday(IntEnum):
    MON = 0
    TUE = 1
    WED = 2
    THU = 3
    FRI = 4
    SAT = 5
    SUN = 6


@dataclass(frozen=True)
class Daily:
    at: time
    kind: ClassVar[Kind] = Kind.DAILY


@dataclass(frozen=True)
class Weekly:
    at: time
    days: frozenset[Weekday]
    kind: ClassVar[Kind] = Kind.WEEKLY


@dataclass(frozen=True)
class Once:
    at: datetime
    kind: ClassVar[Kind] = Kind.ONCE


Trigger = Daily | Weekly | Once


@dataclass(frozen=True)
class Exclusion:
    pattern: str
    matcher: re.Pattern[str]


@dataclass(frozen=True)
class DryRun:
    pass


class FileStrategy(StrEnum):
    FULL = "full"
    VERIFY = "verify"


@dataclass(frozen=True)
class PackStrategy:
    max_pack_bytes: int
    kind: ClassVar[str] = "pack"


Strategy = DryRun | FileStrategy | PackStrategy
DEFAULT_MAX_PACK_BYTES = 1048576


@dataclass(frozen=True)
class Job:
    id: str
    trigger: Trigger
    source: PurePosixPath
    destination: PurePosixPath
    exclusions: tuple[Exclusion, ...]
    strategy: Strategy = DryRun()


@dataclass(frozen=True)
class DisabledJob:
    id: str


@dataclass(frozen=True)
class Schedule:
    timezone: ZoneInfo
    jobs: tuple[Job | DisabledJob, ...]


@dataclass(frozen=True)
class Window:
    start: datetime
    end: datetime


@dataclass(frozen=True)
class Occurrence:
    job: Job
    local_time: datetime


@dataclass(frozen=True)
class ScheduleParsed:
    timezone: str
    jobs_total: int
    event: ClassVar[str] = "SCHEDULE_PARSED"


@dataclass(frozen=True)
class JobEligible:
    job_id: str
    kind: Kind
    now_local: str
    event: ClassVar[str] = "JOB_ELIGIBLE"


@dataclass(frozen=True)
class JobStarted:
    job_id: str
    exclude_count: int
    event: ClassVar[str] = "JOB_STARTED"


@dataclass(frozen=True)
class DestinationStateLoaded:
    job_id: str
    files_total: int
    event: ClassVar[str] = "DEST_STATE_LOADED"


@dataclass(frozen=True)
class StrategySelected:
    job_id: str
    kind: str
    event: ClassVar[str] = "STRATEGY_SELECTED"


@dataclass(frozen=True)
class FileSelected:
    job_id: str
    path: str
    event: ClassVar[str] = "FILE_SELECTED"


@dataclass(frozen=True)
class FileExcluded:
    job_id: str
    path: str
    pattern: str
    event: ClassVar[str] = "FILE_EXCLUDED"


@dataclass(frozen=True)
class FileChecksum:
    job_id: str
    path: str
    size: int
    checksum: str


@dataclass(frozen=True)
class FileBackedUp(FileChecksum):
    event: ClassVar[str] = "FILE_BACKED_UP"


@dataclass(frozen=True)
class FileVerified(FileChecksum):
    event: ClassVar[str] = "FILE_VERIFIED"


@dataclass(frozen=True)
class FileSkippedUnchanged:
    job_id: str
    path: str
    hash: str
    event: ClassVar[str] = "FILE_SKIPPED_UNCHANGED"


@dataclass(frozen=True)
class FilePacked:
    job_id: str
    path: str
    size: int
    pack_id: int
    event: ClassVar[str] = "FILE_PACKED"


@dataclass(frozen=True)
class PackCreated:
    job_id: str
    name: str
    size: int
    timestamp: str
    checksum: str
    tar_size: int
    event: ClassVar[str] = "PACK_CREATED"


@dataclass(frozen=True)
class JobCompleted:
    job_id: str
    selected: int
    excluded: int
    event: ClassVar[str] = "JOB_COMPLETED"


@dataclass(frozen=True)
class FileJobCompleted(JobCompleted):
    total_size: int


@dataclass(frozen=True)
class PackJobCompleted(FileJobCompleted):
    packs: int


@dataclass(frozen=True)
class IncrementalJobCompleted(FileJobCompleted):
    files_skipped_unchanged: int
    dest_state_files: int


Event = (
    ScheduleParsed | JobEligible | JobStarted | DestinationStateLoaded | StrategySelected
    | FileSelected | FileExcluded | FileBackedUp | FileVerified | FileSkippedUnchanged
    | FilePacked | PackCreated | JobCompleted
)


@dataclass(frozen=True)
class FileContent:
    path: str
    data: bytes

    @property
    def size(self) -> int:
        return len(self.data)


Step = Event | FileContent
DestinationState = MappingProxyType[str, str]
EMPTY_DESTINATION: DestinationState = MappingProxyType({})


@dataclass(frozen=True)
class PackEntry:
    file: FileContent
    previous: PackEntry | None


@dataclass(frozen=True)
class PendingPack:
    last_entry: PackEntry
    size: int


@dataclass(frozen=True)
class FileRun:
    process_changed: Callable[[str, FileContent, str], tuple[Step, ...]]
    destination: DestinationState
    total_size: int = 0
    skipped: int = 0


@dataclass(frozen=True)
class PackRun:
    strategy: PackStrategy
    pending: PendingPack | None = None
    packs: int = 0
    total_size: int = 0


class ScheduleLoader(yaml.SafeLoader):
    def resolve(self, kind: type, value: str, implicit: tuple[bool, bool]) -> str:
        tag = super().resolve(kind, value, implicit)
        # Keep bare HH:MM values as strings instead of YAML 1.1 sexagesimal integers.
        if tag == "tag:yaml.org,2002:int" and ":" in value:
            return "tag:yaml.org,2002:str"
        return tag


GLOB_TOKENS = re.compile(r"(?<![^/])\*{2,}/|\*+|\?|\[!?\]?[^\]]*\]|.", re.DOTALL)


def compile_exclusion(pattern: str) -> Exclusion:
    def translate(token: re.Match[str]) -> str:
        value = token[0]
        if value == "*":
            return "[^/]*"
        if value.startswith("**"):
            return "(?:.*/)?" if value.endswith("/") else ".*"
        if value == "?":
            return "[^/]"
        if len(value) > 1 and value.startswith("["):
            translated = fnmatch.translate(value).removesuffix(r"\Z").removesuffix(r"\z")
            return "(?!/)" + translated
        return re.escape(value)

    expression = "".join(map(translate, GLOB_TOKENS.finditer(pattern)))
    return Exclusion(pattern, re.compile(expression, re.DOTALL))


def parse_timestamp(raw: object) -> datetime | InputError:
    if isinstance(raw, datetime):
        parsed = raw
    elif isinstance(raw, str):
        try:
            if not re.search(r"[Tt ]", raw):
                return InputError("expected an ISO 8601 date and time")
            parsed = datetime.fromisoformat(raw[:-1] + "Z" if raw.endswith("z") else raw)
        except ValueError:
            return InputError("expected an ISO 8601 date and time")
    else:
        return InputError("expected an ISO 8601 date and time")
    return parsed.replace(second=0, microsecond=0)


def parse_window(now: str, duration: str) -> Window | InputError:
    timestamp = parse_timestamp(now)
    if isinstance(timestamp, InputError) or timestamp.tzinfo is None:
        return InputError("--now must be an ISO 8601 timestamp with a UTC offset")

    try:
        hours = Decimal(duration)
    except InvalidOperation:
        return InputError("--duration must be a finite, nonnegative number of hours")
    if not hours.is_finite() or hours < 0:
        return InputError("--duration must be a finite, nonnegative number of hours")

    try:
        start = timestamp.astimezone(UTC)
        if hours > timedelta.max.days * 24:
            return InputError("simulation window is outside the supported date range")
        with localcontext() as context:
            context.prec = len(hours.as_tuple().digits) + 2
            minutes = int(hours * 60)
        return Window(start, start + timedelta(minutes=minutes))
    except OverflowError:
        return InputError("simulation window is outside the supported date range")


def parse_trigger(raw: object) -> Trigger | InputError:
    if not isinstance(raw, dict):
        return InputError("when must be a mapping")
    kind, at = raw.get("kind"), raw.get("at")
    if kind == Kind.ONCE:
        timestamp = parse_timestamp(at)
        if isinstance(timestamp, InputError) or timestamp.tzinfo is not None:
            return InputError("once jobs require an ISO 8601 timestamp without an offset")
        return Once(timestamp)
    if kind not in (Kind.DAILY, Kind.WEEKLY):
        return InputError("when.kind must be daily, weekly, or once")
    if not isinstance(at, str) or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", at):
        return InputError("daily and weekly jobs require a time in HH:MM format")
    wall_time = time.fromisoformat(at)
    if kind == Kind.DAILY:
        return Daily(wall_time)

    days = raw.get("days")
    if not isinstance(days, list) or any(
        not isinstance(day, str) or day.upper() not in Weekday.__members__ for day in days
    ):
        return InputError("weekly jobs require a list of three-letter weekday names")
    return Weekly(wall_time, frozenset(Weekday[day.upper()] for day in days))


def parse_strategy(raw: object) -> FileStrategy | PackStrategy | InputError:
    if not isinstance(raw, dict):
        return InputError("strategy must be a mapping")
    options = raw.get("options", {})
    if not isinstance(options, dict):
        return InputError("strategy.options must be a mapping")

    kind = raw.get("kind")
    if kind in (FileStrategy.FULL, FileStrategy.VERIFY):
        return FileStrategy(kind)
    if kind != PackStrategy.kind:
        return InputError("strategy.kind must be full, pack, or verify")

    limit = options.get("max_pack_bytes", DEFAULT_MAX_PACK_BYTES)
    if type(limit) is not int or limit < 0:
        return InputError("strategy.options.max_pack_bytes must be a nonnegative integer")
    return PackStrategy(limit)


def parse_job(raw: object) -> Job | DisabledJob | InputError:
    if not isinstance(raw, dict) or not isinstance(job_id := raw.get("id"), str):
        return InputError("each job must be a mapping with a string id")
    if job_id in ("", ".", "..") or "/" in job_id or "\\" in job_id or "\x00" in job_id:
        return InputError("job id must be a single directory name")
    enabled = raw.get("enabled", True)
    if not isinstance(enabled, bool):
        return InputError("enabled must be true or false")
    trigger = parse_trigger(raw.get("when"))
    if isinstance(trigger, InputError):
        return trigger

    strategy = parse_strategy(raw["strategy"]) if "strategy" in raw else DryRun()
    if isinstance(strategy, InputError):
        return strategy
    source_uri = raw.get("source", None if isinstance(strategy, DryRun) else "mount://")
    if not isinstance(source_uri, str) or not source_uri.startswith("mount://"):
        return InputError("source must begin with mount://")
    source = PurePosixPath(source_uri.removeprefix("mount://"))
    if source.is_absolute() or "\x00" in source_uri:
        return InputError("source must be a relative path within the mount")

    destination_uri = raw.get("destination")
    if not isinstance(destination_uri, str) or not destination_uri.startswith("backup://"):
        return InputError("destination must begin with backup://")
    destination = PurePosixPath(destination_uri.removeprefix("backup://"))
    if destination.is_absolute() or ".." in destination.parts or "\x00" in destination_uri:
        return InputError("destination must be a relative path within the backup directory")

    patterns = raw.get("exclude", [])
    if not isinstance(patterns, list) or any(not isinstance(pattern, str) for pattern in patterns):
        return InputError("exclude must be a list of strings")
    tags = raw.get("tags", [])
    if not isinstance(tags, list) or any(not isinstance(tag, str) for tag in tags):
        return InputError("tags must be a list of strings")
    if not enabled:
        return DisabledJob(job_id)
    return Job(job_id, trigger, source, destination, tuple(map(compile_exclusion, patterns)), strategy)


def parse_schedule(document: str) -> Schedule | InputError:
    try:
        raw = yaml.load(document, Loader=ScheduleLoader)
    except (yaml.YAMLError, ValueError) as error:
        return InputError(f"invalid YAML schedule: {error}")

    if not isinstance(raw, dict) or type(raw.get("version")) is not int or raw["version"] != 1:
        return InputError("schedule version must be 1")
    zone_name = raw.get("timezone", "UTC")
    if not isinstance(zone_name, str):
        return InputError("timezone must be an IANA timezone name")
    try:
        zone = ZoneInfo(zone_name)
    except (ZoneInfoNotFoundError, ValueError):
        return InputError(f"unknown timezone: {zone_name}")

    if not isinstance(raw.get("jobs"), list):
        return InputError("jobs must be a list")
    jobs = tuple(map(parse_job, raw["jobs"]))
    for index, job in enumerate(jobs, start=1):
        if isinstance(job, InputError):
            return InputError(f"job {index}: {job.message}")
    return Schedule(zone, tuple(job for job in jobs if isinstance(job, (Job, DisabledJob))))


def wall_times(trigger: Trigger, window: Window) -> Iterator[datetime]:
    if isinstance(trigger, Once):
        yield trigger.at
        return

    # A timezone offset can place a local date on either side of its UTC date.
    first = max(date.min.toordinal(), window.start.date().toordinal() - 1)
    last = min(date.max.toordinal(), window.end.date().toordinal() + 1)
    for ordinal in range(first, last + 1):
        day = date.fromordinal(ordinal)
        if isinstance(trigger, Daily) or Weekday(day.weekday()) in trigger.days:
            yield datetime.combine(day, trigger.at)


def trigger_instants(wall_time: datetime, zone: ZoneInfo) -> tuple[datetime, ...]:
    def valid_instant(fold: int) -> Iterator[datetime]:
        local = wall_time.replace(tzinfo=zone, fold=fold)
        try:
            instant = local.astimezone(UTC)
            if instant.astimezone(zone).replace(tzinfo=None) == wall_time:
                yield instant
        except OverflowError:
            return

    # Round-tripping skips nonexistent local times and preserves both sides of a fold.
    return tuple(sorted(frozenset(instant for fold in (0, 1) for instant in valid_instant(fold))))


def due_occurrences(schedule: Schedule, window: Window) -> Iterator[Occurrence]:
    jobs = sorted((job for job in schedule.jobs if isinstance(job, Job)), key=lambda job: job.id)
    for job in jobs:
        for wall_time in wall_times(job.trigger, window):
            for instant in trigger_instants(wall_time, schedule.timezone):
                if window.start <= instant <= window.end:
                    yield Occurrence(job, instant.astimezone(schedule.timezone))


def opening_events(occurrence: Occurrence) -> tuple[JobEligible, JobStarted]:
    job = occurrence.job
    local = occurrence.local_time
    timestamp = local.isoformat(timespec="seconds")
    if local.utcoffset() == timedelta(0):
        timestamp = timestamp.removesuffix("+00:00") + "Z"
    return JobEligible(job.id, job.trigger.kind, timestamp), JobStarted(job.id, len(job.exclusions))


def file_event(job: Job, path: PurePosixPath) -> FileSelected | FileExcluded:
    relative_path = path.as_posix()
    match = next((rule for rule in job.exclusions if rule.matcher.fullmatch(relative_path)), None)
    if match is not None:
        return FileExcluded(job.id, relative_path, match.pattern)
    return FileSelected(job.id, relative_path)


def start_strategy(
    job: Job, destination: DestinationState,
) -> tuple[DryRun | FileRun | PackRun, tuple[Event, ...]]:
    strategy = job.strategy
    if isinstance(strategy, DryRun):
        return strategy, ()
    if isinstance(strategy, PackStrategy):
        return PackRun(strategy), (StrategySelected(job.id, strategy.kind),)
    process_changed = backup_file if strategy is FileStrategy.FULL else verify_file
    loaded = (DestinationStateLoaded(job.id, len(destination)),) if destination else ()
    return FileRun(process_changed, destination), (*loaded, StrategySelected(job.id, strategy.value))


def checksum(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def backup_file(job_id: str, file: FileContent, digest: str) -> tuple[Step, ...]:
    return file, FileBackedUp(job_id, file.path, file.size, digest)


def verify_file(job_id: str, file: FileContent, digest: str) -> tuple[Step, ...]:
    return (FileVerified(job_id, file.path, file.size, digest),)


def archive_entries(entry: PackEntry) -> Iterator[FileContent]:
    current: PackEntry | None = entry
    while current is not None:
        yield current.file
        current = current.previous


def create_pack(
    job_id: str, timestamp: str, index: int, pack: PendingPack
) -> tuple[FileContent, PackCreated]:
    with io.BytesIO() as output:
        with tarfile.open(fileobj=output, mode="w", format=tarfile.GNU_FORMAT) as archive:
            for file in reversed(tuple(archive_entries(pack.last_entry))):
                entry = tarfile.TarInfo(file.path)
                entry.size = file.size
                entry.mtime = entry.uid = entry.gid = 0
                entry.mode = 0o644
                entry.uname = entry.gname = ""
                with io.BytesIO(file.data) as content:
                    archive.addfile(entry, content)
        archive_file = FileContent(f"pack-{index}.tar", output.getvalue())
    return archive_file, PackCreated(
        job_id, archive_file.path, pack.size, timestamp,
        checksum(archive_file.data), archive_file.size,
    )


def finalize_pack(
    run: PackRun, job_id: str, timestamp: str
) -> tuple[PackRun, tuple[Step, ...]]:
    if run.pending is None:
        return run, ()
    index = run.packs + 1
    return replace(run, pending=None, packs=index), create_pack(job_id, timestamp, index, run.pending)


def pack_file(
    run: PackRun, job_id: str, timestamp: str, file: FileContent
) -> tuple[PackRun, tuple[Step, ...]]:
    limit = run.strategy.max_pack_bytes
    before: tuple[Step, ...] = ()
    if run.pending is not None and run.pending.size + file.size > limit:
        run, before = finalize_pack(run, job_id, timestamp)
    pending = run.pending
    previous = pending.last_entry if pending is not None else None
    size = pending.size if pending is not None else 0
    packed = FilePacked(job_id, file.path, file.size, run.packs + 1)
    run = replace(
        run,
        pending=PendingPack(PackEntry(file, previous), size + file.size),
        total_size=run.total_size + file.size,
    )
    if file.size > limit:
        run, after = finalize_pack(run, job_id, timestamp)
        return run, (*before, packed, *after)
    return run, (*before, packed)


def process_file(
    run: FileRun | PackRun, job_id: str, timestamp: str, file: FileContent
) -> tuple[FileRun | PackRun, tuple[Step, ...]]:
    if isinstance(run, PackRun):
        return pack_file(run, job_id, timestamp, file)
    digest = checksum(file.data)
    if run.destination.get(file.path) == digest:
        skipped = FileSkippedUnchanged(job_id, file.path, digest)
        return replace(run, skipped=run.skipped + 1), (skipped,)
    return (
        replace(run, total_size=run.total_size + file.size),
        run.process_changed(job_id, file, digest),
    )


def finish_job(
    run: DryRun | FileRun | PackRun, job_id: str, timestamp: str,
    selected: int, excluded: int,
) -> tuple[Step, ...]:
    if isinstance(run, PackRun):
        run, events = finalize_pack(run, job_id, timestamp)
        return (*events, PackJobCompleted(job_id, selected, excluded, run.total_size, run.packs))
    if isinstance(run, FileRun):
        return (IncrementalJobCompleted(
            job_id, selected, excluded, run.total_size, run.skipped, len(run.destination)
        ),)
    return (JobCompleted(job_id, selected, excluded),)


def source_directory(mount: Path, source: PurePosixPath) -> Path:
    root = mount.resolve(strict=True)
    directory = root.joinpath(*source.parts).resolve(strict=True)
    if not directory.is_relative_to(root):
        raise OSError(f"source resolves outside the mount: {source}")
    return directory


def job_destination(backup_root: Path, job: Job) -> Path:
    directory = backup_root.joinpath(*job.destination.parts, job.id)
    if not directory.is_relative_to(backup_root) or directory.resolve() != directory:
        raise OSError(f"destination resolves through a symbolic link or outside the backup root: {directory}")
    return directory


def list_files(directory: Path, skip_directory: Path | None = None) -> Iterator[Path]:
    pending = [directory]
    while pending:
        for path in pending.pop().iterdir():
            if path == skip_directory:
                continue
            if path.is_dir() and not path.is_symlink():
                pending.append(path)
            elif path.is_file():
                yield path


def read_file_checksum(path: Path) -> str:
    with path.open("rb") as file:
        return "sha256:" + hashlib.file_digest(file, "sha256").hexdigest()


def load_destination(directory: Path) -> DestinationState:
    if not directory.exists():
        return EMPTY_DESTINATION
    return MappingProxyType({
        file.relative_to(directory).as_posix(): read_file_checksum(file)
        for file in list_files(directory)
        if file.suffix != ".tar" and not file.is_symlink()
    })


def store_file(directory: Path, content: FileContent) -> None:
    path = directory.joinpath(*PurePosixPath(content.path).parts)
    if path.parent.resolve() != path.parent:
        raise OSError(f"backup file parent resolves through a symbolic link: {path.parent}")
    path.parent.mkdir(parents=True, exist_ok=True)
    # Stage beside the target so an interrupted copy cannot replace a complete backup.
    with tempfile.TemporaryDirectory(dir=path.parent) as staging:
        temporary = Path(staging, "content")
        temporary.write_bytes(content.data)
        temporary.replace(path)


def write_events(events: Iterable[Event]) -> None:
    for event in events:
        print(json.dumps({"event": event.event, **asdict(event)}, separators=(",", ":")))


def execute_steps(destination: Path | None, steps: Iterable[Step]) -> None:
    for step in steps:
        if isinstance(step, FileContent):
            if destination is not None:
                store_file(destination, step)
        else:
            write_events((step,))


def execute_job(mount: Path, backup_root: Path | None, occurrence: Occurrence) -> None:
    job = occurrence.job
    eligible, started = opening_events(occurrence)
    write_events((eligible, started))
    timestamp = eligible.now_local
    destination = job_destination(backup_root, job) if backup_root is not None else None
    state = (
        load_destination(destination)
        if destination is not None and isinstance(job.strategy, FileStrategy)
        else EMPTY_DESTINATION
    )
    run, initial_events = start_strategy(job, state)
    write_events(initial_events)

    directory = source_directory(mount, job.source)
    skip_directory = destination
    if backup_root is not None and directory in backup_root.parents:
        skip_directory = backup_root
    paths = sorted(
        (PurePosixPath(file.relative_to(directory).as_posix()) for file in list_files(directory, skip_directory)),
        key=PurePosixPath.as_posix,
    )
    selected = excluded = 0
    for path in paths:
        selection = file_event(job, path)
        write_events((selection,))
        if isinstance(selection, FileExcluded):
            excluded += 1
            continue
        selected += 1
        if isinstance(run, DryRun):
            continue
        file = FileContent(selection.path, directory.joinpath(*path.parts).read_bytes())
        run, steps = process_file(run, job.id, timestamp, file)
        execute_steps(destination, steps)

    execute_steps(destination, finish_job(run, job.id, timestamp, selected, excluded))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--schedule", type=Path, required=True)
    parser.add_argument("--now", required=True)
    parser.add_argument("--duration", default="24")
    parser.add_argument("--mount", type=Path, required=True)
    parser.add_argument("--backup", type=Path, help="root directory for backup:// destinations")
    args = parser.parse_args()

    window = parse_window(args.now, args.duration)
    if isinstance(window, InputError):
        parser.error(window.message)
    try:
        document = args.schedule.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError) as error:
        parser.error(str(error))
    schedule = parse_schedule(document)
    if isinstance(schedule, InputError):
        parser.error(schedule.message)

    write_events((ScheduleParsed(schedule.timezone.key, len(schedule.jobs)),))
    try:
        backup_root = args.backup.resolve() if args.backup is not None else None
        for occurrence in due_occurrences(schedule, window):
            execute_job(args.mount, backup_root, occurrence)
    except (OSError, RuntimeError) as error:
        print(f"backup_scheduler: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
