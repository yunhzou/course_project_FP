"""Run scheduled backups and report their progress as JSON Lines."""

import argparse
import hashlib
import io
import json
import os
import re
import sys
import tarfile
import tempfile
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
from enum import IntEnum, StrEnum
from fnmatch import translate
from pathlib import Path, PurePosixPath
from types import MappingProxyType
from typing import Callable, ClassVar, Iterable, Iterator, Sequence, TextIO
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml


UTC = timezone.utc
MINUTE_TIME = re.compile(r"[0-9]{2}:[0-9]{2}")
GLOB_TOKEN = re.compile(r"(?<![^/])\*{2,}/|\*+|\?|\[!?\]?[^\]]*\]|.", re.DOTALL)
DEFAULT_MAX_PACK_BYTES = 1_048_576
PACK_NAME = re.compile(r"pack-([1-9][0-9]*)\.tar")


class Error(StrEnum):
    NOW = "now"
    DURATION = "duration"
    WINDOW_RANGE = "window_range"
    VERSION = "version"
    TIMEZONE = "timezone"
    JOBS = "jobs"
    JOB_ID = "job_id"
    ENABLED = "enabled"
    WHEN = "when"
    KIND = "kind"
    ONCE_AT = "once_at"
    CLOCK_AT = "clock_at"
    DAYS = "days"
    SOURCE_SCHEME = "source_scheme"
    SOURCE_PATH = "source_path"
    DESTINATION_SCHEME = "destination_scheme"
    DESTINATION_PATH = "destination_path"
    EXCLUSIONS = "exclusions"
    STRATEGY = "strategy"
    STRATEGY_KIND = "strategy_kind"
    STRATEGY_OPTIONS = "strategy_options"
    PACK_LIMIT = "pack_limit"


@dataclass(frozen=True)
class JobError:
    job_id: str
    error: Error


@dataclass(frozen=True)
class ReadError:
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
    regex: re.Pattern[str]


class StrategyKind(StrEnum):
    FULL = "full"
    PACK = "pack"
    VERIFY = "verify"


@dataclass(frozen=True)
class DryRun:
    pass


@dataclass(frozen=True)
class Full:
    kind: ClassVar[StrategyKind] = StrategyKind.FULL


@dataclass(frozen=True)
class Pack:
    max_bytes: int
    kind: ClassVar[StrategyKind] = StrategyKind.PACK


@dataclass(frozen=True)
class Verify:
    kind: ClassVar[StrategyKind] = StrategyKind.VERIFY


Strategy = DryRun | Full | Pack | Verify
DestinationState = MappingProxyType[str, str]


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
    job: Job


@dataclass(frozen=True)
class ScheduleDefinition:
    timezone: str
    jobs: tuple[Job | DisabledJob, ...]


@dataclass(frozen=True)
class Schedule:
    zone: ZoneInfo
    jobs: tuple[Job | DisabledJob, ...]


@dataclass(frozen=True)
class Window:
    start: datetime
    end: datetime


@dataclass(frozen=True)
class ScheduleParsed:
    event: ClassVar[str] = "SCHEDULE_PARSED"
    timezone: str
    jobs_total: int


@dataclass(frozen=True)
class JobEligible:
    event: ClassVar[str] = "JOB_ELIGIBLE"
    job_id: str
    kind: Kind
    now_local: str


@dataclass(frozen=True)
class JobStarted:
    event: ClassVar[str] = "JOB_STARTED"
    job_id: str
    exclude_count: int


@dataclass(frozen=True)
class DestStateLoaded:
    event: ClassVar[str] = "DEST_STATE_LOADED"
    job_id: str
    files_total: int


@dataclass(frozen=True)
class StrategySelected:
    event: ClassVar[str] = "STRATEGY_SELECTED"
    job_id: str
    kind: StrategyKind


@dataclass(frozen=True)
class FileSelected:
    event: ClassVar[str] = "FILE_SELECTED"
    job_id: str
    path: str


@dataclass(frozen=True)
class FileExcluded:
    event: ClassVar[str] = "FILE_EXCLUDED"
    job_id: str
    path: str
    pattern: str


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
    event: ClassVar[str] = "FILE_SKIPPED_UNCHANGED"
    job_id: str
    path: str
    hash: str


@dataclass(frozen=True)
class FilePacked:
    event: ClassVar[str] = "FILE_PACKED"
    job_id: str
    path: str
    size: int
    pack_id: int


@dataclass(frozen=True)
class PackCreated:
    event: ClassVar[str] = "PACK_CREATED"
    job_id: str
    name: str
    size: int
    timestamp: str
    checksum: str
    tar_size: int


@dataclass(frozen=True)
class PackUpdated(PackCreated):
    event: ClassVar[str] = "PACK_UPDATED"
    old_size: int
    old_checksum: str


@dataclass(frozen=True)
class PackLoaded:
    event: ClassVar[str] = "PACK_LOADED"
    job_id: str
    name: str
    files_total: int
    checksum: str


@dataclass(frozen=True)
class PackUnchanged:
    event: ClassVar[str] = "PACK_UNCHANGED"
    job_id: str
    name: str
    checksum: str


@dataclass(frozen=True)
class PackSkipUnchanged(FilePacked):
    event: ClassVar[str] = "PACK_SKIP_UNCHANGED"
    hash: str


@dataclass(frozen=True)
class JobCompleted:
    event: ClassVar[str] = "JOB_COMPLETED"
    job_id: str
    selected: int
    excluded: int

    def count(self, decision: FileSelected | FileExcluded) -> "JobCompleted":
        if isinstance(decision, FileExcluded):
            return replace(self, excluded=self.excluded + 1)
        return replace(self, selected=self.selected + 1)


@dataclass(frozen=True)
class JobCompletedWithSize(JobCompleted):
    total_size: int


@dataclass(frozen=True)
class JobCompletedWithPacks(JobCompletedWithSize):
    packs: int


@dataclass(frozen=True)
class JobCompletedWithExistingPacks(JobCompletedWithPacks):
    files_skipped_unchanged: int
    dest_state_files: int = 0


@dataclass(frozen=True)
class JobCompletedWithDestination(JobCompletedWithSize):
    files_skipped_unchanged: int
    dest_state_files: int


FileDecision = FileSelected | FileExcluded
FileEvent = FileDecision | FileBackedUp | FileVerified | FileSkippedUnchanged | FilePacked
PackEvent = PackCreated | PackLoaded | PackUnchanged
Event = ScheduleParsed | JobEligible | JobStarted | DestStateLoaded | StrategySelected | FileEvent | PackEvent | JobCompleted


@dataclass(frozen=True)
class WriteBackup:
    path: str
    data: bytes
    event: FileBackedUp | PackCreated


JobOutput = Event | WriteBackup


@dataclass(frozen=True)
class FileContents:
    selection: FileSelected
    data: bytes

    @property
    def size(self) -> int:
        return len(self.data)


@dataclass(frozen=True)
class PackedFile:
    size: int
    digest: str


@dataclass(frozen=True)
class ExistingPack:
    index: int
    files: MappingProxyType[str, PackedFile]
    checksum: str

    @property
    def name(self) -> str:
        return f"pack-{self.index}.tar"

    @property
    def size(self) -> int:
        return sum(file.size for file in self.files.values())


ExistingPacks = MappingProxyType[int, ExistingPack]


@dataclass(frozen=True)
class PackEntry:
    file: FileContents
    fingerprint: PackedFile
    previous: "PackEntry | None"
    size: int

    def __iter__(self) -> Iterator["PackEntry"]:
        entry: PackEntry | None = self
        while entry is not None:
            yield entry
            entry = entry.previous


class ScheduleLoader(yaml.SafeLoader):
    def resolve(self, kind, value, implicit):
        # YAML 1.1 interprets some unquoted clock times as base-60 integers.
        if kind is yaml.ScalarNode and MINUTE_TIME.fullmatch(value):
            return "tag:yaml.org,2002:str"
        return super().resolve(kind, value, implicit)


def floor_minute(value: datetime) -> datetime:
    return value.replace(second=0, microsecond=0)


def parse_window(now: str, duration: str) -> Window | Error:
    try:
        instant = datetime.fromisoformat(now)
    except ValueError:
        return Error.NOW
    if instant.utcoffset() is None:
        return Error.NOW

    try:
        hours = Decimal(duration)
    except InvalidOperation:
        return Error.DURATION
    if not hours.is_finite() or hours < 0:
        return Error.DURATION
    if hours >= Decimal(date.max.toordinal() * 24):
        return Error.WINDOW_RANGE

    try:
        start = floor_minute(instant).astimezone(UTC)
        # Preserve fractional durations without rounding the endpoint up.
        numerator, denominator = hours.as_integer_ratio() if hours >= Decimal("1e-10") else (0, 1)
        elapsed = timedelta(microseconds=numerator * 3_600_000_000 // denominator)
        return Window(start, start + elapsed)
    except OverflowError:
        return Error.WINDOW_RANGE


def glob_token_regex(token: str) -> str:
    if token == "*":
        return "[^/]*"
    if token == "?":
        return "[^/]"
    if token.startswith("**"):
        return "(?:.*/)?" if token.endswith("/") else ".*"
    if token.startswith("[") and len(token) > 1:
        # Use shell character-class rules and explicitly keep classes within a segment.
        char_class = translate(token).removesuffix(r"\Z").removesuffix(r"\z")
        return "(?=[^/])" + char_class
    return re.escape(token)


def parse_exclusion(pattern: str) -> Exclusion:
    expression = "".join(map(glob_token_regex, GLOB_TOKEN.findall(pattern)))
    return Exclusion(pattern, re.compile(expression, re.DOTALL))


def parse_trigger(raw: object) -> Trigger | Error:
    if not isinstance(raw, dict):
        return Error.WHEN
    kind, at = raw.get("kind"), raw.get("at")
    if kind == Kind.ONCE:
        try:
            local = datetime.fromisoformat(at) if isinstance(at, str) else at
        except ValueError:
            return Error.ONCE_AT
        if (
            not isinstance(local, datetime)
            or local.tzinfo is not None
            or (isinstance(at, str) and not any(separator in at for separator in ("T", "t", " ")))
        ):
            return Error.ONCE_AT
        return Once(floor_minute(local))

    if kind not in (Kind.DAILY, Kind.WEEKLY):
        return Error.KIND
    if not isinstance(at, str) or not MINUTE_TIME.fullmatch(at):
        return Error.CLOCK_AT
    try:
        clock_time = time.fromisoformat(at)
    except ValueError:
        return Error.CLOCK_AT
    if kind == Kind.DAILY:
        return Daily(clock_time)

    days = raw.get("days")
    if not isinstance(days, list) or not all(isinstance(day, str) for day in days):
        return Error.DAYS
    try:
        return Weekly(clock_time, frozenset(Weekday[day.upper()] for day in days))
    except KeyError:
        return Error.DAYS


def parse_strategy(raw: object) -> Full | Pack | Verify | Error:
    if not isinstance(raw, dict):
        return Error.STRATEGY
    options = raw.get("options", {})
    if not isinstance(options, dict):
        return Error.STRATEGY_OPTIONS
    match raw.get("kind"):
        case StrategyKind.FULL:
            return Full()
        case StrategyKind.PACK:
            limit = options.get("max_pack_bytes", DEFAULT_MAX_PACK_BYTES)
            if type(limit) is not int or limit < 0:
                return Error.PACK_LIMIT
            return Pack(limit)
        case StrategyKind.VERIFY:
            return Verify()
        case _:
            return Error.STRATEGY_KIND


def parse_job(raw: object) -> Job | DisabledJob | Error | JobError:
    if not isinstance(raw, dict) or not isinstance(raw.get("id"), str):
        return Error.JOB_ID
    job_id = raw["id"]
    if job_id in ("", ".", "..") or "/" in job_id or "\0" in job_id:
        return JobError(job_id, Error.JOB_ID)
    enabled = raw.get("enabled", True)
    if type(enabled) is not bool:
        return JobError(job_id, Error.ENABLED)
    trigger = parse_trigger(raw.get("when"))
    if isinstance(trigger, Error):
        return JobError(job_id, trigger)
    source = raw.get("source")
    if not isinstance(source, str) or not source.startswith("mount://"):
        return JobError(job_id, Error.SOURCE_SCHEME)
    relative_source = PurePosixPath(source.removeprefix("mount://"))
    if relative_source.is_absolute() or ".." in relative_source.parts or "\0" in source:
        return JobError(job_id, Error.SOURCE_PATH)
    destination = raw.get("destination")
    if not isinstance(destination, str) or not destination.startswith("backup://"):
        return JobError(job_id, Error.DESTINATION_SCHEME)
    relative_destination = PurePosixPath(destination.removeprefix("backup://"))
    if relative_destination.is_absolute() or ".." in relative_destination.parts or "\0" in destination:
        return JobError(job_id, Error.DESTINATION_PATH)
    patterns = raw.get("exclude", [])
    if not isinstance(patterns, list) or not all(isinstance(pattern, str) for pattern in patterns):
        return JobError(job_id, Error.EXCLUSIONS)
    strategy = parse_strategy(raw["strategy"]) if "strategy" in raw else DryRun()
    if isinstance(strategy, Error):
        return JobError(job_id, strategy)
    job = Job(job_id, trigger, relative_source, relative_destination, tuple(map(parse_exclusion, patterns)), strategy)
    return job if enabled else DisabledJob(job)


def parse_schedule(raw: object) -> ScheduleDefinition | Error | JobError:
    if not isinstance(raw, dict) or type(raw.get("version")) is not int or raw["version"] != 1:
        return Error.VERSION
    name = raw.get("timezone", "UTC")
    if not isinstance(name, str):
        return Error.TIMEZONE
    jobs = raw.get("jobs")
    if not isinstance(jobs, list):
        return Error.JOBS
    parsed = tuple(map(parse_job, jobs))
    error = next((job for job in parsed if isinstance(job, (Error, JobError))), None)
    if error is not None:
        return error
    return ScheduleDefinition(name, tuple(job for job in parsed if isinstance(job, (Job, DisabledJob))))


def local_dates(window: Window) -> Iterator[date]:
    # A time zone can shift the UTC calendar date by at most one day.
    first = max(date.min.toordinal(), window.start.date().toordinal() - 1)
    last = min(date.max.toordinal(), window.end.date().toordinal() + 1)
    return map(date.fromordinal, range(first, last + 1))


def local_triggers(trigger: Trigger, window: Window) -> Iterator[datetime]:
    match trigger:
        case Once(at):
            yield at
        case Daily(at):
            yield from (datetime.combine(day, at) for day in local_dates(window))
        case Weekly(at, days):
            if days:
                yield from (
                    datetime.combine(day, at) for day in local_dates(window) if day.weekday() in days
                )


def falls_in_window(local: datetime, zone: ZoneInfo, window: Window) -> bool:
    for fold in (0, 1):
        try:
            instant = local.replace(tzinfo=zone, fold=fold).astimezone(UTC)
            if window.start <= instant <= window.end:
                # Round-tripping discards wall times skipped when clocks move forward.
                if instant.astimezone(zone).replace(tzinfo=None) == local:
                    return True
        except OverflowError:
            continue
    return False


def due_jobs(schedule: Schedule, window: Window) -> tuple[Job, ...]:
    return tuple(sorted(
        (
            job for job in schedule.jobs
            if isinstance(job, Job) and any(
                falls_in_window(local, schedule.zone, window)
                for local in local_triggers(job.trigger, window)
            )
        ),
        key=lambda job: job.id,
    ))


def local_now(window: Window, zone: ZoneInfo) -> str:
    value = window.start.astimezone(zone).isoformat(timespec="seconds")
    return value.removesuffix("+00:00") + "Z" if value.endswith("+00:00") else value


def file_event(job: Job, path: str) -> FileDecision:
    match = next((rule for rule in job.exclusions if rule.regex.fullmatch(path)), None)
    if match is not None:
        return FileExcluded(job.id, path, match.pattern)
    return FileSelected(job.id, path)


def checksum(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def back_up_file(file: FileContents, digest: str) -> WriteBackup:
    selected = file.selection
    event = FileBackedUp(selected.job_id, selected.path, file.size, digest)
    return WriteBackup(selected.path, file.data, event)


def verify_file(file: FileContents, digest: str) -> FileVerified:
    selected = file.selection
    return FileVerified(selected.job_id, selected.path, file.size, digest)


@dataclass(frozen=True)
class IndividualExecution:
    process: Callable[[FileContents, str], WriteBackup | FileVerified]
    destination_state: DestinationState
    total_size: int = 0
    skipped: int = 0

    def add(self, file: FileContents) -> tuple["IndividualExecution", tuple[JobOutput, ...]]:
        selected = file.selection
        digest = checksum(file.data)
        if self.destination_state.get(selected.path) == digest:
            event = FileSkippedUnchanged(selected.job_id, selected.path, digest)
            return replace(self, skipped=self.skipped + 1), (event,)
        return replace(self, total_size=self.total_size + file.size), (self.process(file, digest),)

    def finish(self, completion: JobCompleted) -> Iterator[Event]:
        yield JobCompletedWithDestination(
            completion.job_id, completion.selected, completion.excluded,
            self.total_size, self.skipped, len(self.destination_state),
        )


def tar_bytes(files: Iterable[FileContents]) -> bytes:
    with io.BytesIO() as stream:
        with tarfile.open(fileobj=stream, mode="w", format=tarfile.GNU_FORMAT, encoding="utf-8") as archive:
            for file in files:
                info = tarfile.TarInfo(file.selection.path)
                info.size = file.size
                info.mtime = 0
                info.mode = 0o644
                info.uid = info.gid = 0
                info.uname = info.gname = ""
                with io.BytesIO(file.data) as contents:
                    archive.addfile(info, contents)
        return stream.getvalue()


def parse_pack(index: int, data: bytes) -> ExistingPack | ReadError:
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:", encoding="utf-8") as archive:
            files: dict[str, PackedFile] = {}
            for member in archive:
                if not member.isfile():
                    continue
                path = PurePosixPath(member.name).as_posix()
                if path in files:
                    return ReadError(f"duplicate file member: {member.name}")
                contents = archive.extractfile(member)
                if contents is None:
                    return ReadError(f"cannot read file member: {member.name}")
                with contents:
                    digest = "sha256:" + hashlib.file_digest(contents, "sha256").hexdigest()
                files[path] = PackedFile(member.size, digest)
    except (tarfile.TarError, OSError, ValueError) as error:
        return ReadError(str(error))
    return ExistingPack(index, MappingProxyType(files), checksum(data))


@dataclass(frozen=True)
class PackExecution:
    max_bytes: int
    timestamp: str
    existing_packs: ExistingPacks
    index: int = 1
    entries: PackEntry | None = None
    total_size: int = 0
    skipped: int = 0

    def flush(self) -> tuple["PackExecution", tuple[WriteBackup | PackUnchanged, ...]]:
        if self.entries is None:
            return self, ()
        next_pack = replace(self, index=self.index + 1, entries=None)
        job_id = self.entries.file.selection.job_id
        name = f"pack-{self.index}.tar"
        old = self.existing_packs.get(self.index)
        entries = tuple(self.entries)
        if old is not None and old.files == {
            entry.file.selection.path: entry.fingerprint for entry in entries
        }:
            return next_pack, (PackUnchanged(job_id, name, old.checksum),)

        archive = tar_bytes(entry.file for entry in reversed(entries))
        fields = (job_id, name, self.entries.size, self.timestamp, checksum(archive), len(archive))
        event = (
            PackCreated(*fields) if old is None
            else PackUpdated(*fields, old.size, old.checksum)
        )
        return next_pack, (WriteBackup(name, archive, event),)

    def add(self, file: FileContents) -> tuple["PackExecution", tuple[JobOutput, ...]]:
        current = self
        size = self.entries.size if self.entries is not None else 0
        before = ()
        if size + file.size > self.max_bytes:
            current, before = self.flush()
            size = 0

        selection = file.selection
        fingerprint = PackedFile(file.size, checksum(file.data))
        fields = (selection.job_id, selection.path, file.size, current.index)
        old = current.existing_packs.get(current.index)
        packed = (
            PackSkipUnchanged(*fields, fingerprint.digest)
            if old is not None and old.files.get(selection.path) == fingerprint
            else FilePacked(*fields)
        )
        current = replace(
            current, entries=PackEntry(file, fingerprint, current.entries, size + file.size),
            total_size=current.total_size + file.size,
            skipped=current.skipped + isinstance(packed, PackSkipUnchanged),
        )
        # An unchanged pack completes before the selection that starts the next pack.
        selected = (
            (*before, selection) if before and isinstance(before[0], PackUnchanged)
            else (selection, *before)
        )
        if file.size > self.max_bytes:
            current, after = current.flush()
            return current, (*selected, packed, *after)
        return current, (*selected, packed)

    def finish(self, completion: JobCompleted) -> Iterator[JobOutput]:
        final, events = self.flush()
        yield from events
        fields = (
            completion.job_id, completion.selected, completion.excluded,
            final.total_size, final.index - 1,
        )
        if self.existing_packs:
            yield JobCompletedWithExistingPacks(*fields, final.skipped)
        else:
            yield JobCompletedWithPacks(*fields)


def start_execution(
    strategy: DryRun | Full | Verify, destination_state: DestinationState,
) -> DryRun | IndividualExecution:
    match strategy:
        case DryRun():
            return strategy
        case Full():
            return IndividualExecution(back_up_file, destination_state)
        case Verify():
            return IndividualExecution(verify_file, destination_state)


def read_schedule(path: Path) -> Schedule | Error | JobError | ReadError:
    try:
        with path.open(encoding="utf-8") as stream:
            raw = yaml.load(stream, Loader=ScheduleLoader)
    except (OSError, UnicodeError, ValueError, yaml.YAMLError) as error:
        return ReadError(f"cannot read schedule {path}: {error}")
    definition = parse_schedule(raw)
    if isinstance(definition, (Error, JobError)):
        return definition
    try:
        zone = ZoneInfo(definition.timezone)
    except (ValueError, ZoneInfoNotFoundError):
        return ReadError(f"unknown IANA time zone: {definition.timezone}")
    return Schedule(zone, definition.jobs)


def raise_walk_error(error: OSError) -> None:
    raise error


def source_directory(mount: Path, source: PurePosixPath) -> Path:
    root = mount.resolve()
    directory = root.joinpath(*source.parts).resolve()
    if not directory.is_relative_to(root):
        raise OSError(f"source is outside the mount: {source}")
    return directory


def list_source_files(directory: Path) -> tuple[str, ...]:
    return tuple(
        path.relative_to(directory).as_posix()
        for parent, _, filenames in os.walk(directory, onerror=raise_walk_error)
        for name in filenames
        if (path := Path(parent, name)).is_file()
    )


def destination_directory(backup: Path, job: Job) -> Path:
    root = backup.resolve()
    directory = root.joinpath(*job.destination.parts).resolve()
    if not directory.is_relative_to(root):
        raise OSError(f"destination is outside the backup root: {job.destination}")
    job_directory = directory / job.id
    if job_directory.is_symlink():
        raise OSError(f"backup job directory is a symbolic link: {job_directory}")
    return job_directory


def read_checksum(path: Path) -> str:
    with path.open("rb") as stream:
        return "sha256:" + hashlib.file_digest(stream, "sha256").hexdigest()


def load_destination_state(directory: Path | None, strategy: Strategy) -> DestinationState:
    if directory is None or not isinstance(strategy, (Full, Verify)) or not directory.exists():
        return MappingProxyType({})
    return MappingProxyType({
        path.relative_to(directory).as_posix(): read_checksum(path)
        for parent, _, filenames in os.walk(directory, onerror=raise_walk_error)
        for name in filenames
        if (path := Path(parent, name)).suffix != ".tar" and not path.is_symlink() and path.is_file()
    })


def load_packs(directory: Path | None) -> ExistingPacks | ReadError:
    if directory is None or not directory.exists():
        return MappingProxyType({})
    packs: dict[int, ExistingPack] = {}
    paths = sorted(
        (int(match[1]), path)
        for path in directory.iterdir()
        if (match := PACK_NAME.fullmatch(path.name)) and not path.is_symlink() and path.is_file()
    )
    for index, path in paths:
        pack = parse_pack(index, path.read_bytes())
        if isinstance(pack, ReadError):
            return ReadError(f"cannot read pack {path}: {pack.message}")
        packs[index] = pack
    return MappingProxyType(packs)


def store_backup(directory: Path, output: WriteBackup) -> None:
    path = directory / output.path
    parent = path.parent.resolve()
    if not parent.is_relative_to(directory):
        raise OSError(f"backup path is outside the job directory: {path}")
    parent.mkdir(parents=True, exist_ok=True)
    # Replace the previous copy only after the new contents have been written.
    with tempfile.NamedTemporaryFile(dir=parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(output.data)
            stream.close()
            temporary.replace(parent / path.name)
        finally:
            temporary.unlink(missing_ok=True)


def run_job(job: Job, mount: Path, timestamp: str, backup: Path | None = None) -> Iterator[Event | ReadError]:
    yield JobStarted(job.id, len(job.exclusions))
    strategy = job.strategy
    destination = destination_directory(backup, job) if backup is not None else None
    destination_state = load_destination_state(destination, strategy)
    if destination_state:
        yield DestStateLoaded(job.id, len(destination_state))
    if not isinstance(strategy, DryRun):
        yield StrategySelected(job.id, strategy.kind)

    if isinstance(strategy, Pack):
        packs = load_packs(destination)
        if isinstance(packs, ReadError):
            yield packs
            return
        for pack in packs.values():
            yield PackLoaded(job.id, pack.name, len(pack.files), pack.checksum)
        execution = PackExecution(strategy.max_bytes, timestamp, packs)
    else:
        execution = start_execution(strategy, destination_state)

    directory = source_directory(mount, job.source)
    completion = JobCompleted(job.id, 0, 0)
    for path in sorted(list_source_files(directory)):
        decision = file_event(job, path)
        completion = completion.count(decision)
        if not isinstance(execution, PackExecution) or isinstance(decision, FileExcluded):
            yield decision
        if isinstance(decision, FileSelected) and not isinstance(execution, DryRun):
            file = FileContents(decision, (directory / path).read_bytes())
            execution, outputs = execution.add(file)
            yield from apply_outputs(destination, outputs)

    if isinstance(execution, DryRun):
        yield completion
    else:
        yield from apply_outputs(destination, execution.finish(completion))


def apply_outputs(directory: Path | None, outputs: Iterable[JobOutput]) -> Iterator[Event]:
    for output in outputs:
        if isinstance(output, WriteBackup):
            if directory is not None:
                store_backup(directory, output)
            yield output.event
        else:
            yield output


def emit(stream: TextIO, event: Event) -> None:
    line = json.dumps({"event": event.event, **asdict(event)}, separators=(",", ":"))
    stream.write(line + "\n")


def error_message(error: Error | JobError | ReadError) -> str:
    if isinstance(error, ReadError):
        return error.message
    if isinstance(error, JobError):
        return f"{error.job_id}: {error_message(error.error)}"
    return {
        Error.NOW: "--now must be an ISO-8601 timestamp with a time zone offset",
        Error.DURATION: "--duration must be a nonnegative number of hours",
        Error.WINDOW_RANGE: "simulation window exceeds the supported datetime range",
        Error.VERSION: "the schedule must be a mapping with version 1",
        Error.TIMEZONE: "timezone must be an IANA time zone name",
        Error.JOBS: "jobs must be a list",
        Error.JOB_ID: "each job must be a mapping with an id that is a single directory name",
        Error.ENABLED: "enabled must be a boolean",
        Error.WHEN: "when must be a mapping",
        Error.KIND: "when.kind must be daily, weekly, or once",
        Error.ONCE_AT: "once.at must be an ISO timestamp without a time zone",
        Error.CLOCK_AT: "at must be a 24-hour HH:MM time",
        Error.DAYS: "weekly.days must be a list of three-letter English weekday names",
        Error.SOURCE_SCHEME: "source must start with mount://",
        Error.SOURCE_PATH: "source must be relative to the mount",
        Error.DESTINATION_SCHEME: "destination must start with backup://",
        Error.DESTINATION_PATH: "destination must be relative to the backup root",
        Error.EXCLUSIONS: "exclude must be a list of glob strings",
        Error.STRATEGY: "strategy must be a mapping",
        Error.STRATEGY_KIND: "strategy.kind must be full, pack, or verify",
        Error.STRATEGY_OPTIONS: "strategy.options must be a mapping",
        Error.PACK_LIMIT: "strategy.options.max_pack_bytes must be a nonnegative integer",
    }[error]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--schedule", required=True, type=Path)
    parser.add_argument("--now", required=True)
    parser.add_argument("--duration", default="24", help="simulation duration in hours")
    parser.add_argument("--mount", required=True, type=Path)
    parser.add_argument("--backup", type=Path, help="root directory for storing and reading backups")
    args = parser.parse_args(argv)

    window = parse_window(args.now, args.duration)
    if isinstance(window, Error):
        print(error_message(window), file=sys.stderr)
        return 1
    schedule = read_schedule(args.schedule)
    if not isinstance(schedule, Schedule):
        print(error_message(schedule), file=sys.stderr)
        return 1

    try:
        emit(sys.stdout, ScheduleParsed(schedule.zone.key, len(schedule.jobs)))
        now_local = local_now(window, schedule.zone)
        for job in due_jobs(schedule, window):
            emit(sys.stdout, JobEligible(job.id, job.trigger.kind, now_local))
            for event in run_job(job, args.mount, now_local, args.backup):
                if isinstance(event, ReadError):
                    print(error_message(event), file=sys.stderr)
                    return 1
                emit(sys.stdout, event)
    except (OSError, OverflowError) as error:
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
