"""Run a backup schedule and emit JSON Lines."""

from __future__ import annotations

import argparse
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime, time, timedelta, timezone
from decimal import Context, Decimal, InvalidOperation
from enum import IntEnum
from fnmatch import translate
from hashlib import file_digest, sha256
from io import BytesIO
import json
import os
from pathlib import Path, PurePosixPath
import re
import sys
import tarfile
from tempfile import NamedTemporaryFile
from types import MappingProxyType
from typing import ClassVar
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml


@dataclass(frozen=True)
class Error:
    message: str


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
    kind: ClassVar[str] = "daily"


@dataclass(frozen=True)
class Weekly:
    at: time
    days: frozenset[Weekday]
    kind: ClassVar[str] = "weekly"


@dataclass(frozen=True)
class Once:
    at: datetime
    kind: ClassVar[str] = "once"


Trigger = Daily | Weekly | Once


@dataclass(frozen=True)
class Exclusion:
    pattern: str
    matcher: re.Pattern[str]


@dataclass(frozen=True)
class DryRun:
    pass


@dataclass(frozen=True)
class Full:
    kind: ClassVar[str] = "full"


@dataclass(frozen=True)
class Verify:
    kind: ClassVar[str] = "verify"


@dataclass(frozen=True)
class Pack:
    max_pack_bytes: int = 1048576
    kind: ClassVar[str] = "pack"


Strategy = Full | Verify | Pack


@dataclass(frozen=True)
class Job:
    id: str
    trigger: Trigger
    source: PurePosixPath
    destination: PurePosixPath
    exclusions: tuple[Exclusion, ...]
    strategy: Strategy | DryRun = DryRun()


@dataclass(frozen=True)
class DisabledJob:
    job: Job


@dataclass(frozen=True)
class Schedule:
    timezone_name: str
    jobs: tuple[Job | DisabledJob, ...]


@dataclass(frozen=True)
class Window:
    start: datetime
    end: datetime


@dataclass(frozen=True)
class ScheduleParsed:
    timezone: str
    jobs_total: int
    event: ClassVar[str] = "SCHEDULE_PARSED"


@dataclass(frozen=True)
class JobEligible:
    job_id: str
    kind: str
    now_local: str
    event: ClassVar[str] = "JOB_ELIGIBLE"


@dataclass(frozen=True)
class JobStarted:
    job_id: str
    exclude_count: int
    event: ClassVar[str] = "JOB_STARTED"


@dataclass(frozen=True)
class DestStateLoaded:
    job_id: str
    files_total: int
    event: ClassVar[str] = "DEST_STATE_LOADED"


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
class JobCompleted:
    job_id: str
    selected: int
    excluded: int
    event: ClassVar[str] = "JOB_COMPLETED"


@dataclass(frozen=True)
class StrategySelected:
    job_id: str
    kind: str
    event: ClassVar[str] = "STRATEGY_SELECTED"


@dataclass(frozen=True)
class FileProcessed:
    job_id: str
    path: str
    size: int
    checksum: str


@dataclass(frozen=True)
class FileBackedUp(FileProcessed):
    event: ClassVar[str] = "FILE_BACKED_UP"


@dataclass(frozen=True)
class FileVerified(FileProcessed):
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
class PackSkipUnchanged(FilePacked):
    hash: str
    event: ClassVar[str] = "PACK_SKIP_UNCHANGED"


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
class PackUpdated(PackCreated):
    old_size: int
    old_checksum: str
    event: ClassVar[str] = "PACK_UPDATED"


@dataclass(frozen=True)
class PackLoaded:
    job_id: str
    name: str
    files_total: int
    checksum: str
    event: ClassVar[str] = "PACK_LOADED"


@dataclass(frozen=True)
class PackUnchanged:
    job_id: str
    name: str
    checksum: str
    event: ClassVar[str] = "PACK_UNCHANGED"


@dataclass(frozen=True)
class StrategyCompleted(JobCompleted):
    total_size: int


@dataclass(frozen=True)
class PackCompleted(StrategyCompleted):
    packs: int


@dataclass(frozen=True)
class IncrementalPackCompleted(PackCompleted):
    files_skipped_unchanged: int
    dest_state_files: int = field(default=0, init=False)


@dataclass(frozen=True)
class IncrementalCompleted(StrategyCompleted):
    files_skipped_unchanged: int
    dest_state_files: int


FileEvent = FileSelected | FileExcluded
Event = (
    ScheduleParsed | JobEligible | JobStarted | FileEvent | JobCompleted
    | DestStateLoaded | StrategySelected | FileBackedUp | FileVerified
    | FilePacked | PackCreated | FileSkippedUnchanged | PackLoaded | PackUnchanged
)

_CLOCK_TIME = re.compile(r"[0-9]{2}:[0-9]{2}")
_PACK_NAME = re.compile(r"pack-([1-9][0-9]*)\.tar")
_GLOB_TOKEN = re.compile(
    r"(?:(?<=/)|^)\*{2,}/|\*{2,}|\*|\?|\[(?:!)?\]?[^\]]*\]|.",
    re.DOTALL,
)


def glob_fragment(token: str) -> str:
    if token.endswith("/") and token.startswith("**"):
        return r"(?:[^/]+/)*"
    if token.startswith("**"):
        return r".*"
    if token == "*":
        return r"[^/]*"
    if token == "?":
        return r"[^/]"
    if token.startswith("[") and len(token) > 1:
        # Reuse the standard glob character-class syntax without its end anchor.
        return r"(?!/)" + translate(token).removesuffix(r"\Z").removesuffix(r"\z")
    return re.escape(token)


def parse_exclusion(pattern: str) -> Exclusion:
    expression = "".join(glob_fragment(token) for token in _GLOB_TOKEN.findall(pattern))
    return Exclusion(pattern, re.compile(expression, re.DOTALL))


def parse_timestamp(raw: object) -> datetime | Error:
    if isinstance(raw, str) and re.search(r"[Tt ]", raw):
        try:
            normalized = raw[:-1] + "+00:00" if raw.endswith(("Z", "z")) else raw
            return datetime.fromisoformat(normalized)
        except ValueError:
            pass
    return Error("expected an ISO 8601 timestamp")


def floor_minute(timestamp: datetime) -> datetime:
    return timestamp.replace(second=0, microsecond=0)


def parse_trigger(raw: object) -> Trigger | Error:
    if not isinstance(raw, dict):
        return Error("when must be a mapping")
    kind, at = raw.get("kind"), raw.get("at")
    if kind == "once":
        timestamp = parse_timestamp(at)
        if isinstance(timestamp, Error) or timestamp.tzinfo is not None:
            return Error("when.at must be an ISO 8601 timestamp without an offset")
        return Once(floor_minute(timestamp))
    if kind not in ("daily", "weekly"):
        return Error("when.kind must be daily, weekly, or once")
    if not isinstance(at, str) or _CLOCK_TIME.fullmatch(at) is None:
        return Error("when.at must be a time in HH:MM format")
    try:
        clock_time = time.fromisoformat(at)
    except ValueError:
        return Error("when.at must be a valid 24-hour time")
    if kind == "daily":
        return Daily(clock_time)
    days = raw.get("days")
    if not isinstance(days, list) or not all(isinstance(day, str) for day in days):
        return Error("when.days must be a list of three-letter weekdays")
    try:
        return Weekly(clock_time, frozenset(Weekday[day.upper()] for day in days))
    except KeyError:
        return Error("when.days must contain three-letter weekdays")


def parse_strategy(raw: object) -> Strategy | Error:
    if not isinstance(raw, dict):
        return Error("strategy must be a mapping")
    options = raw.get("options", {})
    if not isinstance(options, dict):
        return Error("strategy.options must be a mapping")
    match raw.get("kind"):
        case "full":
            return Full()
        case "verify":
            return Verify()
        case "pack":
            limit = options.get("max_pack_bytes", Pack.max_pack_bytes)
            if type(limit) is not int or limit < 0:
                return Error("strategy.options.max_pack_bytes must be a nonnegative integer")
            return Pack(limit)
        case _:
            return Error("strategy.kind must be full, pack, or verify")


def parse_job(raw: object) -> Job | DisabledJob | Error:
    if not isinstance(raw, dict):
        return Error("must be a mapping")
    job_id = raw.get("id")
    if not isinstance(job_id, str):
        return Error("id must be a string")
    if job_id in ("", ".", "..") or any(char in job_id for char in ("/", "\\", "\0")):
        return Error("id must be a single directory name")
    enabled = raw.get("enabled", True)
    if not isinstance(enabled, bool):
        return Error("enabled must be a boolean")
    # Strategy jobs can omit the source to use the mount root.
    source = raw.get("source", "mount://" if "strategy" in raw else None)
    if not isinstance(source, str) or not source.startswith("mount://"):
        return Error("source must start with mount://")
    relative_source = PurePosixPath(source.removeprefix("mount://"))
    if relative_source.is_absolute() or ".." in relative_source.parts:
        return Error("source must be relative to the mount root")
    destination = raw.get("destination")
    if not isinstance(destination, str) or not destination.startswith("backup://"):
        return Error("destination must start with backup://")
    destination_path = destination.removeprefix("backup://")
    relative_destination = PurePosixPath(destination_path)
    if (
        relative_destination.is_absolute()
        or ".." in relative_destination.parts
        or any(char in destination_path for char in ("\\", "\0"))
    ):
        return Error("destination must be relative to the backup root")
    exclusions = raw.get("exclude", [])
    if not isinstance(exclusions, list) or not all(isinstance(rule, str) for rule in exclusions):
        return Error("exclude must be a list of strings")
    tags = raw.get("tags", [])
    if not isinstance(tags, list) or not all(isinstance(tag, str) for tag in tags):
        return Error("tags must be a list of strings")
    trigger = parse_trigger(raw.get("when"))
    if isinstance(trigger, Error):
        return trigger
    strategy = parse_strategy(raw["strategy"]) if "strategy" in raw else DryRun()
    if isinstance(strategy, Error):
        return strategy
    job = Job(
        job_id, trigger, relative_source, relative_destination,
        tuple(map(parse_exclusion, exclusions)), strategy,
    )
    return job if enabled else DisabledJob(job)


def parse_schedule(raw: object) -> Schedule | Error:
    if not isinstance(raw, dict) or type(raw.get("version")) is not int or raw["version"] != 1:
        return Error("schedule must be a mapping with version 1")
    timezone_name, jobs = raw.get("timezone", "UTC"), raw.get("jobs")
    if not isinstance(timezone_name, str):
        return Error("timezone must be an IANA timezone name")
    if not isinstance(jobs, list):
        return Error("jobs must be a list")
    parsed_jobs = tuple(map(parse_job, jobs))
    for index, job in enumerate(parsed_jobs):
        if isinstance(job, Error):
            return Error(f"jobs[{index}]: {job.message}")
    return Schedule(timezone_name, tuple(job for job in parsed_jobs if not isinstance(job, Error)))


def parse_window(now: str, duration: str) -> Window | Error:
    timestamp = parse_timestamp(now)
    if isinstance(timestamp, Error) or timestamp.tzinfo is None:
        return Error("--now must be an ISO 8601 timestamp with an offset")
    try:
        hours = Decimal(duration)
    except InvalidOperation:
        return Error("--duration must be a nonnegative number of hours")
    if not hours.is_finite() or hours < 0:
        return Error("--duration must be a nonnegative number of hours")
    if hours >= 24 * date.max.toordinal():
        return Error("the scheduling window is outside the supported date range")
    try:
        start = floor_minute(timestamp.astimezone(timezone.utc))
        # Whole-minute triggers cannot fall within the fractional part of the final minute.
        context = Context(prec=max(28, len(hours.as_tuple().digits) + 2))
        minutes = int(context.multiply(hours, Decimal(60)))
        return Window(start, start + timedelta(minutes=minutes))
    except OverflowError:
        return Error("the scheduling window is outside the supported date range")


def local_time_is_due(wall_time: datetime, zone: ZoneInfo, window: Window) -> bool:
    for fold in (0, 1):
        try:
            instant = wall_time.replace(tzinfo=zone, fold=fold).astimezone(timezone.utc)
            # A missing wall time cannot round-trip through UTC during a clock change.
            round_trip = instant.astimezone(zone).replace(tzinfo=None)
        except OverflowError:
            continue
        if round_trip == wall_time and window.start <= floor_minute(instant) <= window.end:
            return True
    return False


def is_due(trigger: Trigger, zone: ZoneInfo, window: Window) -> bool:
    if isinstance(trigger, Once):
        return local_time_is_due(trigger.at, zone, window)
    if isinstance(trigger, Weekly) and not trigger.days:
        return False
    # A timezone offset can move a local calendar date one day either side of UTC.
    first_day = max(date.min.toordinal(), window.start.date().toordinal() - 1)
    last_day = min(date.max.toordinal(), window.end.date().toordinal() + 1)
    days = map(date.fromordinal, range(first_day, last_day + 1))
    return any(
        local_time_is_due(datetime.combine(day, trigger.at), zone, window)
        for day in days
        if isinstance(trigger, Daily) or Weekday(day.weekday()) in trigger.days
    )


def due_jobs(schedule: Schedule, zone: ZoneInfo, window: Window) -> tuple[Job, ...]:
    due = (
        job for job in schedule.jobs
        if isinstance(job, Job) and is_due(job.trigger, zone, window)
    )
    return tuple(sorted(due, key=lambda job: job.id))


def format_local(instant: datetime, zone: ZoneInfo) -> str:
    local = floor_minute(instant.astimezone(zone))
    timestamp = local.replace(tzinfo=None).isoformat(timespec="seconds")
    offset = local.strftime("%z")
    return timestamp + ("Z" if offset == "+0000" else f"{offset[:3]}:{offset[3:5]}")


def classify_file(job: Job, path: str) -> FileEvent:
    for exclusion in job.exclusions:
        if exclusion.matcher.fullmatch(path):
            return FileExcluded(job.id, path, exclusion.pattern)
    return FileSelected(job.id, path)


def classify_files(job: Job, paths: tuple[str, ...]) -> tuple[FileEvent, ...]:
    return tuple(classify_file(job, path) for path in sorted(paths))


def summarize_files(job_id: str, files: tuple[FileEvent, ...]) -> JobCompleted:
    selected = sum(isinstance(event, FileSelected) for event in files)
    return JobCompleted(job_id, selected, len(files) - selected)


@dataclass(frozen=True)
class FileContents:
    selection: FileSelected
    data: bytes

    @property
    def size(self) -> int:
        return len(self.data)


@dataclass(frozen=True)
class EmptyPack:
    size: ClassVar[int] = 0


@dataclass(frozen=True)
class PackEntry:
    path: str
    size: int
    hash: str


@dataclass(frozen=True)
class StoredPack:
    members: frozenset[PackEntry]
    files_total: int
    size: int
    checksum: str


StoredPacks = Mapping[int, StoredPack]


@dataclass(frozen=True)
class PackMember:
    file: FileContents
    entry: PackEntry
    previous: PackMember | EmptyPack


@dataclass(frozen=True)
class OpenPack:
    newest: PackMember
    size: int


@dataclass(frozen=True)
class Packing:
    strategy: Pack
    stored: StoredPacks
    index: int = 1
    pending: OpenPack | EmptyPack = EmptyPack()


@dataclass(frozen=True)
class PackRun:
    packing: Packing
    total_size: int = 0
    skipped: int = 0


DestinationState = frozenset[tuple[str, str]]


@dataclass(frozen=True)
class IncrementalRun:
    strategy: Full | Verify | DryRun
    destination_state: DestinationState
    total_size: int = 0
    skipped: int = 0


@dataclass(frozen=True)
class BackupWrite:
    path: str
    data: bytes
    event: FileBackedUp | PackCreated


Run = IncrementalRun | PackRun
Output = Event | BackupWrite


def checksum(data: bytes) -> str:
    return f"sha256:{sha256(data).hexdigest()}"


def pack_name(index: int) -> str:
    return f"pack-{index}.tar"


def parse_pack(data: bytes) -> StoredPack | Error:
    members: list[PackEntry] = []
    try:
        with tarfile.open(fileobj=BytesIO(data), mode="r:") as archive:
            for entry in archive:
                if not entry.isfile():
                    continue
                contents = archive.extractfile(entry)
                if contents is None:
                    return Error(f"cannot read tar member {entry.name}")
                with contents:
                    digest = file_digest(contents, "sha256").hexdigest()
                path = PurePosixPath(entry.name).as_posix()
                members.append(PackEntry(path, entry.size, f"sha256:{digest}"))
    except (tarfile.TarError, OSError, ValueError, OverflowError) as error:
        return Error(str(error))
    return StoredPack(
        frozenset(members), len(members), sum(member.size for member in members), checksum(data),
    )


def pack_members(pack: OpenPack) -> tuple[PackMember, ...]:
    members: list[PackMember] = []
    member: PackMember | EmptyPack = pack.newest
    while isinstance(member, PackMember):
        members.append(member)
        member = member.previous
    return tuple(reversed(members))


def tar_bytes(members: tuple[PackMember, ...]) -> bytes:
    with BytesIO() as buffer:
        with tarfile.open(fileobj=buffer, mode="w", format=tarfile.GNU_FORMAT) as archive:
            for member in members:
                file = member.file
                entry = tarfile.TarInfo(member.entry.path)
                entry.size = file.size
                entry.mtime = 0
                entry.mode = 0o644
                entry.uid = entry.gid = 0
                entry.uname = entry.gname = ""
                archive.addfile(entry, BytesIO(file.data))
        return buffer.getvalue()


def finalize_pack(packing: Packing, pack: OpenPack, timestamp: str) -> PackUnchanged | BackupWrite:
    job_id = pack.newest.file.selection.job_id
    name = pack_name(packing.index)
    previous = packing.stored.get(packing.index)
    members = pack_members(pack)
    if (
        previous is not None
        and previous.files_total == len(members)
        and previous.members == frozenset(member.entry for member in members)
    ):
        return PackUnchanged(job_id, name, previous.checksum)

    archive = tar_bytes(members)
    fields = (job_id, name, pack.size, timestamp, checksum(archive), len(archive))
    event = (
        PackCreated(*fields)
        if previous is None
        else PackUpdated(*fields, previous.size, previous.checksum)
    )
    return BackupWrite(event.name, archive, event)


def pack_file_event(packing: Packing, file: FileContents, entry: PackEntry) -> FilePacked:
    previous = packing.stored.get(packing.index)
    fields = (file.selection.job_id, entry.path, entry.size, packing.index)
    if previous is not None and entry in previous.members:
        return PackSkipUnchanged(*fields, entry.hash)
    return FilePacked(*fields)


def pack_file(
    packing: Packing, file: FileContents, timestamp: str
) -> tuple[Packing, tuple[Output, ...]]:
    pending = packing.pending
    events: tuple[Output, ...] = (file.selection,)
    limit = packing.strategy.max_pack_bytes
    if isinstance(pending, OpenPack) and pending.size + file.size > limit:
        closed = finalize_pack(packing, pending, timestamp)
        if isinstance(closed, PackUnchanged):
            events = (closed, file.selection)
        else:
            events = (file.selection, closed)
        packing = replace(packing, index=packing.index + 1)
        pending = EmptyPack()

    previous = pending.newest if isinstance(pending, OpenPack) else pending
    entry = PackEntry(file.selection.path, file.size, checksum(file.data))
    pack = OpenPack(PackMember(file, entry, previous), pending.size + file.size)
    packed = pack_file_event(packing, file, entry)
    events = (*events, packed)
    if file.size > limit:
        return (
            replace(packing, index=packing.index + 1, pending=EmptyPack()),
            (*events, finalize_pack(packing, pack, timestamp)),
        )
    return replace(packing, pending=pack), events


def process_incremental(
    run: IncrementalRun, file: FileContents,
) -> tuple[IncrementalRun, tuple[Output, ...]]:
    job_id, path = file.selection.job_id, file.selection.path
    digest = checksum(file.data)
    if (path, digest) in run.destination_state:
        return replace(run, skipped=run.skipped + 1), (FileSkippedUnchanged(job_id, path, digest),)

    match run.strategy:
        case Full():
            event = FileBackedUp(job_id, path, file.size, digest)
            return replace(run, total_size=run.total_size + file.size), (
                BackupWrite(path, file.data, event),
            )
        case Verify():
            event = FileVerified(job_id, path, file.size, digest)
            return replace(run, total_size=run.total_size + file.size), (event,)
        case DryRun():
            return run, ()


def process_file(run: Run, file: FileContents, timestamp: str) -> tuple[Run, tuple[Output, ...]]:
    if isinstance(run, IncrementalRun):
        updated, outputs = process_incremental(run, file)
        return updated, (file.selection, *outputs)
    packing, outputs = pack_file(run.packing, file, timestamp)
    skipped = run.skipped + sum(isinstance(output, PackSkipUnchanged) for output in outputs)
    return PackRun(packing, run.total_size + file.size, skipped), outputs


def complete_strategy(
    run: Run, summary: JobCompleted, timestamp: str
) -> tuple[Output, ...]:
    counts = (summary.job_id, summary.selected, summary.excluded, run.total_size)
    if isinstance(run, IncrementalRun):
        if isinstance(run.strategy, DryRun) and not run.destination_state:
            return (summary,)
        return (IncrementalCompleted(*counts, run.skipped, len(run.destination_state)),)

    packing = run.packing
    packs = packing.index if isinstance(packing.pending, OpenPack) else packing.index - 1
    completed = (
        IncrementalPackCompleted(*counts, packs, run.skipped)
        if packing.stored
        else PackCompleted(*counts, packs)
    )
    if isinstance(packing.pending, OpenPack):
        return (finalize_pack(packing, packing.pending, timestamp), completed)
    return (completed,)


def event_json(event: Event) -> str:
    return json.dumps({"event": event.event, **asdict(event)}, separators=(",", ":"))


class ScheduleLoader(yaml.SafeLoader):
    def resolve(self, kind, value, implicit):
        tag = super().resolve(kind, value, implicit)
        if tag == "tag:yaml.org,2002:bool" and value.lower() not in ("true", "false"):
            # YAML 1.2 treats plain values such as "on" and "off" as strings.
            return "tag:yaml.org,2002:str"
        if tag == "tag:yaml.org,2002:timestamp" or (
            tag == "tag:yaml.org,2002:int" and _CLOCK_TIME.fullmatch(value)
        ):
            # Preserve plain YAML times and timestamps for the domain parsers.
            return "tag:yaml.org,2002:str"
        return tag


def read_schedule(path: Path) -> Schedule | Error:
    try:
        raw = yaml.load(path.read_text(encoding="utf-8"), Loader=ScheduleLoader)
    except (OSError, UnicodeError, yaml.YAMLError, ValueError) as error:
        return Error(f"{path}: {error}")
    return parse_schedule(raw)


def read_paths(root: Path, ignored: Path | None = None) -> tuple[str, ...] | Error:
    try:
        paths: list[str] = []
        directories = [root]
        while directories:
            directory = directories.pop()
            with os.scandir(directory) as entries:
                for entry in entries:
                    path = Path(entry.path)
                    if path == ignored:
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        directories.append(path)
                    elif entry.is_file():
                        paths.append(path.relative_to(root).as_posix())
        return tuple(paths)
    except (OSError, ValueError) as error:
        return Error(f"{root}: {error}")


def read_file(root: Path, selection: FileSelected) -> FileContents | Error:
    path = root / selection.path
    try:
        return FileContents(selection, path.read_bytes())
    except (OSError, ValueError) as error:
        return Error(f"{path}: {error}")


def read_destination(root: Path | None) -> DestinationState | Error:
    if root is None:
        return frozenset()
    try:
        root.stat()
    except FileNotFoundError:
        return frozenset()
    except OSError as error:
        return Error(f"{root}: {error}")

    paths = read_paths(root)
    if isinstance(paths, Error):
        return paths
    entries: list[tuple[str, str]] = []
    for relative_path in sorted(paths):
        path = root / relative_path
        if path.suffix == ".tar":
            continue
        try:
            with path.open("rb") as handle:
                digest = file_digest(handle, "sha256").hexdigest()
        except OSError as error:
            return Error(f"{path}: {error}")
        entries.append((relative_path, f"sha256:{digest}"))
    return frozenset(entries)


def read_stored_packs(root: Path | None) -> StoredPacks | Error:
    if root is None:
        return MappingProxyType({})
    try:
        entries = os.scandir(root)
    except FileNotFoundError:
        return MappingProxyType({})
    except OSError as error:
        return Error(f"{root}: {error}")

    paths: list[tuple[int, Path]] = []
    try:
        with entries:
            for entry in entries:
                match = _PACK_NAME.fullmatch(entry.name)
                if match is not None and entry.is_file():
                    paths.append((int(match[1]), Path(entry.path)))
    except OSError as error:
        return Error(f"{root}: {error}")

    packs: dict[int, StoredPack] = {}
    for index, path in sorted(paths):
        try:
            data = path.read_bytes()
        except OSError as error:
            return Error(f"{path}: {error}")
        pack = parse_pack(data)
        if isinstance(pack, Error):
            return Error(f"{path}: {pack.message}")
        packs[index] = pack
    return MappingProxyType(packs)


def write_backup(root: Path, output: BackupWrite) -> Error | None:
    path = root / output.path
    try:
        if not path.parent.resolve().is_relative_to(root):
            return Error(f"{path}: backup path leaves the job destination")
        path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=path.parent, delete=False) as handle:
            temporary = Path(handle.name)
            try:
                handle.write(output.data)
                handle.close()
                temporary.replace(path)
            finally:
                temporary.unlink(missing_ok=True)
    except (OSError, ValueError, RuntimeError) as error:
        return Error(f"{path}: {error}")
    return None


def emit_outputs(outputs: tuple[Output, ...], destination: Path | None) -> Error | None:
    for output in outputs:
        if isinstance(output, BackupWrite):
            if destination is not None:
                error = write_backup(destination, output)
                if isinstance(error, Error):
                    return error
            print(event_json(output.event))
        else:
            print(event_json(output))
    return None


def start_run(job: Job, destination: Path | None) -> Run | Error:
    strategy = job.strategy
    if isinstance(strategy, Pack):
        packs = read_stored_packs(destination)
        if isinstance(packs, Error):
            return packs
        return PackRun(Packing(strategy, packs))
    state = read_destination(destination)
    if isinstance(state, Error):
        return state
    return IncrementalRun(strategy, state)


def opening_events(job_id: str, run: Run) -> tuple[Event, ...]:
    if isinstance(run, PackRun):
        loaded = (
            PackLoaded(job_id, pack_name(index), pack.files_total, pack.checksum)
            for index, pack in run.packing.stored.items()
        )
        return (StrategySelected(job_id, Pack.kind), *loaded)
    events = (
        (DestStateLoaded(job_id, len(run.destination_state)),)
        if run.destination_state
        else ()
    )
    if isinstance(run.strategy, DryRun):
        return events
    return (*events, StrategySelected(job_id, run.strategy.kind))


def execute_job(
    job: Job, mount: Path, backup: Path | None, timestamp: str,
) -> Error | None:
    source = mount / job.source
    destination = None
    try:
        root = source.resolve()
        if backup is not None:
            destination = (backup / job.destination / job.id).resolve()
            if destination == backup or not destination.is_relative_to(backup):
                return Error(f"{destination}: job destination must be inside the backup root")
    except (OSError, ValueError, RuntimeError) as error:
        return Error(str(error))

    run = start_run(job, destination)
    if isinstance(run, Error):
        return run
    for event in opening_events(job.id, run):
        print(event_json(event))

    ignored = destination
    if backup is not None and backup != root and backup.is_relative_to(root):
        ignored = backup
    paths = read_paths(root, ignored)
    if isinstance(paths, Error):
        return paths
    files = classify_files(job, paths)
    list_only = (
        isinstance(run, IncrementalRun)
        and isinstance(run.strategy, DryRun)
        and not run.destination_state
    )
    for event in files:
        if isinstance(event, FileExcluded) or list_only:
            print(event_json(event))
            continue
        file = read_file(root, event)
        if isinstance(file, Error):
            print(event_json(event))
            return file
        run, outputs = process_file(run, file, timestamp)
        error = emit_outputs(outputs, destination)
        if isinstance(error, Error):
            return error
    return emit_outputs(complete_strategy(run, summarize_files(job.id, files), timestamp), destination)


def fail(error: Error) -> int:
    print(error.message, file=sys.stderr)
    return 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--schedule", required=True, type=Path)
    parser.add_argument("--now", required=True)
    parser.add_argument("--duration", default="24")
    parser.add_argument("--mount", required=True, type=Path)
    parser.add_argument("--backup", type=Path, help="root directory for stored backups")
    args = parser.parse_args()

    window = parse_window(args.now, args.duration)
    if isinstance(window, Error):
        return fail(window)
    schedule = read_schedule(args.schedule)
    if isinstance(schedule, Error):
        return fail(schedule)
    try:
        zone = ZoneInfo(schedule.timezone_name)
    except (ZoneInfoNotFoundError, ValueError):
        return fail(Error(f"unknown timezone: {schedule.timezone_name}"))

    print(event_json(ScheduleParsed(schedule.timezone_name, len(schedule.jobs))))
    try:
        now_local = format_local(window.start, zone)
    except OverflowError:
        return fail(Error("--now is outside the supported range in the schedule timezone"))
    try:
        backup = args.backup.resolve() if args.backup is not None else None
    except (OSError, ValueError, RuntimeError) as error:
        return fail(Error(str(error)))
    for job in due_jobs(schedule, zone, window):
        print(event_json(JobEligible(job.id, job.trigger.kind, now_local)))
        print(event_json(JobStarted(job.id, len(job.exclusions))))
        result = execute_job(job, args.mount, backup, now_local)
        if isinstance(result, Error):
            return fail(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
