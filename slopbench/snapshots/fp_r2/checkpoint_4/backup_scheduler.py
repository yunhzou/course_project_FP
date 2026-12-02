"""Run scheduled backups and write their event history to stdout."""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import io
import json
import os
import re
import stat
import sys
import tarfile
import tempfile
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
from enum import IntEnum, StrEnum
from pathlib import Path, PurePosixPath
from types import MappingProxyType
from typing import ClassVar
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml


@dataclass(frozen=True)
class Error:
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


@dataclass(frozen=True)
class Exclusion:
    pattern: str
    matcher: re.Pattern[str]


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
class Verify:
    kind: ClassVar[StrategyKind] = StrategyKind.VERIFY


@dataclass(frozen=True)
class Pack:
    max_pack_bytes: int
    kind: ClassVar[StrategyKind] = StrategyKind.PACK


@dataclass(frozen=True)
class Job:
    id: str
    when: Daily | Weekly | Once
    source: PurePosixPath
    destination: PurePosixPath
    exclude: tuple[Exclusion, ...]
    strategy: DryRun | Full | Verify | Pack = DryRun()


@dataclass(frozen=True)
class DisabledJob:
    pass


@dataclass(frozen=True)
class Schedule:
    timezone: str
    jobs_total: int
    enabled_jobs: tuple[Job, ...]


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
    kind: Kind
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
class StrategySelected:
    job_id: str
    kind: StrategyKind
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
class FileSkippedUnchanged:
    job_id: str
    path: str
    hash: str
    event: ClassVar[str] = "FILE_SKIPPED_UNCHANGED"


@dataclass(frozen=True)
class FileVerified(FileChecksum):
    event: ClassVar[str] = "FILE_VERIFIED"


@dataclass(frozen=True)
class PackFileEvent:
    job_id: str
    path: str
    size: int
    pack_id: int


@dataclass(frozen=True)
class FilePacked(PackFileEvent):
    event: ClassVar[str] = "FILE_PACKED"


@dataclass(frozen=True)
class PackLoaded:
    job_id: str
    name: str
    files_total: int
    checksum: str
    event: ClassVar[str] = "PACK_LOADED"


@dataclass(frozen=True)
class PackSkipUnchanged(PackFileEvent):
    hash: str
    event: ClassVar[str] = "PACK_SKIP_UNCHANGED"


@dataclass(frozen=True)
class PackUnchanged:
    job_id: str
    name: str
    checksum: str
    event: ClassVar[str] = "PACK_UNCHANGED"


@dataclass(frozen=True)
class PackWritten:
    job_id: str
    name: str
    size: int
    timestamp: str
    checksum: str
    tar_size: int


@dataclass(frozen=True)
class PackCreated(PackWritten):
    event: ClassVar[str] = "PACK_CREATED"


@dataclass(frozen=True)
class PackUpdated(PackWritten):
    old_size: int
    old_checksum: str
    event: ClassVar[str] = "PACK_UPDATED"


@dataclass(frozen=True)
class JobCompleted:
    job_id: str
    selected: int
    excluded: int
    event: ClassVar[str] = "JOB_COMPLETED"


@dataclass(frozen=True)
class StrategyCompleted(JobCompleted):
    total_size: int


@dataclass(frozen=True)
class IncrementalCompleted(StrategyCompleted):
    files_skipped_unchanged: int
    dest_state_files: int


@dataclass(frozen=True)
class PackingCompleted(StrategyCompleted):
    packs: int


@dataclass(frozen=True)
class IncrementalPackingCompleted(PackingCompleted):
    files_skipped_unchanged: int
    dest_state_files: int = field(default=0, init=False)


Event = (
    ScheduleParsed | JobEligible | JobStarted | DestStateLoaded | StrategySelected
    | FileSelected | FileExcluded | FileBackedUp | FileSkippedUnchanged | FileVerified
    | FilePacked | PackCreated | PackLoaded | PackSkipUnchanged | PackUnchanged
    | PackUpdated | JobCompleted
)
WALL_TIME = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")
GLOB_TOKEN = re.compile(r"\[!?(?:\][^\]]*|[^\]]+)\]|\*{2,}/?|\*|\?|.", re.DOTALL)
DEFAULT_MAX_PACK_BYTES = 1_048_576
PACK_NAME = re.compile(r"pack-([1-9][0-9]*)\.tar")


class ScheduleLoader(yaml.SafeLoader):
    def resolve(self, kind, value, implicit):
        tag = super().resolve(kind, value, implicit)
        # Preserve plain wall times and ISO timestamps for the schedule parser.
        if tag == "tag:yaml.org,2002:timestamp" or (
            kind is yaml.ScalarNode and WALL_TIME.fullmatch(value)
        ):
            return "tag:yaml.org,2002:str"
        return tag


def glob_token_expression(token: re.Match[str]) -> str:
    value = token.group()
    if value == "*":
        return "[^/]*"
    if value == "?":
        return "[^/]"
    if value.startswith("**"):
        if not value.endswith("/"):
            return ".*"
        if token.start() == 0 or token.string[token.start() - 1] == "/":
            return "(?:[^/]+/)*"
        return ".*/"
    if len(value) > 1 and value.startswith("["):
        # Keep fnmatch's class and range handling, with the anchors removed.
        expression = fnmatch.translate(value).removeprefix("(?s:").rpartition(")")[0]
        return "(?!/)" + expression
    return re.escape(value)


def parse_exclusion(pattern: str) -> Exclusion:
    expression = "".join(map(glob_token_expression, GLOB_TOKEN.finditer(pattern)))
    return Exclusion(pattern, re.compile(expression, re.DOTALL))


def parse_time_rule(raw: object) -> Daily | Weekly | Once | Error:
    if not isinstance(raw, dict):
        return Error("when must be a mapping")
    kind, at = raw.get("kind"), raw.get("at")
    if kind == Kind.ONCE:
        if not isinstance(at, str) or not re.search(r"[Tt ]\d", at):
            return Error("once jobs require a local ISO timestamp")
        try:
            local = datetime.fromisoformat(at)
        except ValueError:
            return Error("once jobs require a local ISO timestamp")
        if local.tzinfo is not None:
            return Error("once jobs require a timestamp without a timezone")
        return Once(local.replace(second=0, microsecond=0))
    if kind not in (Kind.DAILY, Kind.WEEKLY):
        return Error("when.kind must be daily, weekly, or once")
    if not isinstance(at, str) or not WALL_TIME.fullmatch(at):
        return Error("daily and weekly jobs require an HH:MM wall time")
    wall_time = time.fromisoformat(at)
    if kind == Kind.DAILY:
        return Daily(wall_time)
    days = raw.get("days")
    if not isinstance(days, list) or any(not isinstance(day, str) for day in days):
        return Error("weekly jobs require a list of three-letter weekdays")
    try:
        return Weekly(wall_time, frozenset(Weekday[day.upper()] for day in days))
    except KeyError:
        return Error("weekly jobs require three-letter English weekdays")


def parse_source(raw: object) -> PurePosixPath | Error:
    if not isinstance(raw, str) or not raw.startswith("mount://"):
        return Error("source must start with mount://")
    path = PurePosixPath(raw.removeprefix("mount://"))
    if path.is_absolute():
        return Error("source must be relative to the mount")
    return path


def parse_destination(raw: object) -> PurePosixPath | Error:
    if not isinstance(raw, str) or not raw.startswith("backup://"):
        return Error("destination must start with backup://")
    path = PurePosixPath(raw.removeprefix("backup://"))
    if path.is_absolute() or ".." in path.parts or "\0" in raw:
        return Error("destination must be a relative path inside the backup root")
    return path


def parse_strategy(raw: object) -> Full | Verify | Pack | Error:
    if not isinstance(raw, dict):
        return Error("strategy must be a mapping")
    kind, options = raw.get("kind"), raw.get("options", {})
    if not isinstance(options, dict):
        return Error("strategy.options must be a mapping")
    if kind == StrategyKind.FULL:
        return Full()
    if kind == StrategyKind.VERIFY:
        return Verify()
    if kind != StrategyKind.PACK:
        return Error("strategy.kind must be full, pack, or verify")
    limit = options.get("max_pack_bytes", DEFAULT_MAX_PACK_BYTES)
    if type(limit) is not int or limit < 0:
        return Error("strategy.options.max_pack_bytes must be a nonnegative integer")
    return Pack(limit)


def parse_job(raw: object) -> Job | DisabledJob | Error:
    if not isinstance(raw, dict) or not isinstance(raw.get("id"), str):
        return Error("each job must be a mapping with a string id")
    job_id = raw["id"]
    if job_id in ("", ".", "..") or "/" in job_id or "\0" in job_id:
        return Error("job id must be a single directory name")
    enabled, rules = raw.get("enabled", True), raw.get("exclude", [])
    tags = raw.get("tags", [])
    if not isinstance(enabled, bool):
        return Error("enabled must be a boolean")
    if not isinstance(rules, list) or any(not isinstance(rule, str) for rule in rules):
        return Error("exclude must be a list of glob strings")
    if not isinstance(tags, list) or any(not isinstance(tag, str) for tag in tags):
        return Error("tags must be a list of strings")
    when, source = parse_time_rule(raw.get("when")), parse_source(raw.get("source"))
    if isinstance(when, Error):
        return when
    if isinstance(source, Error):
        return source
    destination = parse_destination(raw.get("destination"))
    if isinstance(destination, Error):
        return destination
    strategy = parse_strategy(raw["strategy"]) if "strategy" in raw else DryRun()
    if isinstance(strategy, Error):
        return strategy
    if not enabled:
        return DisabledJob()
    return Job(job_id, when, source, destination, tuple(map(parse_exclusion, rules)), strategy)


def parse_schedule(document: str) -> Schedule | Error:
    try:
        raw = yaml.load(document, Loader=ScheduleLoader)
    except (yaml.YAMLError, ValueError) as error:
        return Error(f"invalid YAML schedule: {error}")
    if not isinstance(raw, dict) or type(raw.get("version")) is not int or raw["version"] != 1:
        return Error("schedule version must be 1")
    name, jobs = raw.get("timezone", "UTC"), raw.get("jobs")
    if not isinstance(name, str) or not isinstance(jobs, list):
        return Error("schedule requires a timezone name and a jobs list")
    parsed = tuple(map(parse_job, jobs))
    failure = next((job for job in parsed if isinstance(job, Error)), None)
    if failure is not None:
        return failure
    return Schedule(name, len(jobs), tuple(job for job in parsed if isinstance(job, Job)))


def parse_window(now: str, duration: str) -> Window | Error:
    try:
        iso_timestamp = now[:-1] + "+00:00" if now.endswith(("Z", "z")) else now
        timestamp = datetime.fromisoformat(iso_timestamp)
        if timestamp.tzinfo is None:
            return Error("--now requires a timezone offset")
        start = timestamp.astimezone(timezone.utc).replace(second=0, microsecond=0)
    except (ValueError, OverflowError):
        return Error("--now must be an ISO 8601 timestamp with a timezone offset")
    try:
        hours = Decimal(duration)
        if not hours.is_finite() or hours < 0:
            return Error("--duration must be a finite, nonnegative number of hours")
        if hours >= 24 * date.max.toordinal():
            return Error("--duration extends beyond the supported calendar")
        if hours * 60 < 1:
            return Window(start, start)
        numerator, denominator = hours.as_integer_ratio()
        return Window(start, start + timedelta(minutes=(numerator * 60) // denominator))
    except InvalidOperation:
        return Error("--duration must be a number of hours")
    except OverflowError:
        return Error("--duration extends beyond the supported calendar")


def in_window(wall: datetime, window: Window, zone: ZoneInfo) -> bool:
    # A local minute can occur twice during a rollback, or be skipped entirely.
    for fold in (0, 1):
        try:
            instant = wall.replace(tzinfo=zone, fold=fold).astimezone(timezone.utc)
            if window.start <= instant <= window.end:
                if instant.astimezone(zone).replace(tzinfo=None) == wall:
                    return True
        except OverflowError:
            continue
    return False


def window_dates(window: Window) -> Iterator[date]:
    # IANA offsets are shorter than one day in either direction.
    first = max(date.min.toordinal(), window.start.date().toordinal() - 1)
    last = min(date.max.toordinal(), window.end.date().toordinal() + 1)
    return map(date.fromordinal, range(first, last + 1))


def is_due(rule: Daily | Weekly | Once, window: Window, zone: ZoneInfo) -> bool:
    if isinstance(rule, Once):
        return in_window(rule.at, window, zone)
    dates = window_dates(window)
    if isinstance(rule, Weekly):
        if not rule.days:
            return False
        dates = (day for day in dates if Weekday(day.weekday()) in rule.days)
    return any(in_window(datetime.combine(day, rule.at), window, zone) for day in dates)


def due_jobs(schedule: Schedule, window: Window, zone: ZoneInfo) -> tuple[Job, ...]:
    jobs = (job for job in schedule.enabled_jobs if is_due(job.when, window, zone))
    return tuple(sorted(jobs, key=lambda job: job.id))


def local_now(window: Window, zone: ZoneInfo) -> str:
    local = window.start.astimezone(zone).replace(second=0, microsecond=0)
    # Some historical IANA offsets include seconds. Emit only ±HH:MM.
    timestamp = local.isoformat(timespec="seconds")
    offset = timestamp[19:25]
    return timestamp[:19] + ("Z" if offset in ("+00:00", "-00:00") else offset)


def file_event(job: Job, path: str) -> FileSelected | FileExcluded:
    match = next((rule for rule in job.exclude if rule.matcher.fullmatch(path)), None)
    return FileSelected(job.id, path) if match is None else FileExcluded(job.id, path, match.pattern)


@dataclass(frozen=True)
class BackupFile:
    path: str
    data: bytes

    @property
    def size(self) -> int:
        return len(self.data)


@dataclass(frozen=True)
class StoreFile:
    file: BackupFile
    event: FileBackedUp | PackCreated | PackUpdated


Operation = Event | StoreFile


@dataclass(frozen=True)
class Incremental:
    strategy: Full | Verify
    previous: Mapping[str, str]


@dataclass(frozen=True)
class PackMember:
    size: int
    digest: str


@dataclass(frozen=True)
class ExistingPack:
    index: int
    size: int
    digest: str
    members: Mapping[str, PackMember]

    @property
    def name(self) -> str:
        return pack_name(self.index)


@dataclass(frozen=True)
class EmptyPack:
    index: int


@dataclass(frozen=True)
class OpenPack:
    index: int
    size: int
    file: BackupFile
    member: PackMember
    previous: EmptyPack | OpenPack


@dataclass(frozen=True)
class Packing:
    limit: int
    pending: EmptyPack | OpenPack
    previous: Mapping[int, ExistingPack]


def checksum(data: bytes) -> str:
    return f"sha256:{hashlib.sha256(data).hexdigest()}"


def pack_name(index: int) -> str:
    return f"pack-{index}.tar"


def pack_entries(entry: OpenPack | EmptyPack) -> Iterator[OpenPack]:
    while isinstance(entry, OpenPack):
        yield entry
        entry = entry.previous


def parse_existing_pack(index: int, data: bytes) -> ExistingPack | Error:
    name = pack_name(index)
    members: dict[str, PackMember] = {}
    try:
        with io.BytesIO(data) as buffer, tarfile.open(fileobj=buffer, mode="r:") as archive:
            for entry in archive:
                if not entry.isfile():
                    continue
                path = PurePosixPath(entry.name)
                if not path.parts or path.is_absolute() or ".." in path.parts:
                    return Error(f"invalid file path in {name}: {entry.name}")
                key = path.as_posix()
                if key in members:
                    return Error(f"duplicate file in {name}: {key}")
                content = archive.extractfile(entry)
                if content is None:
                    return Error(f"cannot read {key} in {name}")
                with content:
                    digest = hashlib.file_digest(content, "sha256").hexdigest()
                members[key] = PackMember(entry.size, f"sha256:{digest}")
    except (OSError, ValueError, EOFError, tarfile.TarError) as error:
        return Error(f"cannot read {name}: {error}")
    return ExistingPack(
        index, sum(member.size for member in members.values()), checksum(data),
        MappingProxyType(members),
    )


def tar_bytes(files: tuple[BackupFile, ...]) -> bytes:
    with io.BytesIO() as buffer:
        with tarfile.open(
            fileobj=buffer, mode="w", format=tarfile.GNU_FORMAT, encoding="utf-8"
        ) as archive:
            for file in files:
                entry = tarfile.TarInfo(file.path)
                entry.size = file.size
                entry.mtime = entry.uid = entry.gid = 0
                entry.mode = 0o644
                entry.uname = entry.gname = ""
                with io.BytesIO(file.data) as content:
                    archive.addfile(entry, content)
        return buffer.getvalue()


def finalize_pack(
    pack: OpenPack, previous: Mapping[int, ExistingPack], job_id: str, timestamp: str,
) -> StoreFile | PackUnchanged | Error:
    name = pack_name(pack.index)
    old = previous.get(pack.index)
    entries = tuple(pack_entries(pack))
    if old is not None and old.members == {entry.file.path: entry.member for entry in entries}:
        return PackUnchanged(job_id, name, old.digest)
    try:
        data = tar_bytes(tuple(entry.file for entry in reversed(entries)))
    except (OSError, ValueError, tarfile.TarError) as error:
        return Error(f"cannot create {name}: {error}")
    fields = (job_id, name, pack.size, timestamp, checksum(data), len(data))
    event = PackCreated(*fields) if old is None else PackUpdated(*fields, old.size, old.digest)
    return StoreFile(BackupFile(name, data), event)


def add_to_pack(pack: EmptyPack | OpenPack, file: BackupFile) -> OpenPack:
    previous_size = pack.size if isinstance(pack, OpenPack) else 0
    member = PackMember(file.size, checksum(file.data))
    return OpenPack(pack.index, previous_size + file.size, file, member, pack)


def packed_file_event(
    pack: OpenPack, previous: Mapping[int, ExistingPack], job_id: str,
) -> FilePacked | PackSkipUnchanged:
    file = pack.file
    old = previous.get(pack.index)
    if old is not None and old.members.get(file.path) == pack.member:
        return PackSkipUnchanged(job_id, file.path, file.size, pack.index, pack.member.digest)
    return FilePacked(job_id, file.path, file.size, pack.index)


def pack_file(
    packing: Packing, job_id: str, timestamp: str, file: BackupFile
) -> tuple[Packing, tuple[Operation, ...]] | Error:
    pack = packing.pending
    operations: tuple[Operation, ...] = ()
    if isinstance(pack, OpenPack) and pack.size + file.size > packing.limit:
        created = finalize_pack(pack, packing.previous, job_id, timestamp)
        if isinstance(created, Error):
            return created
        operations = (created,)
        pack = EmptyPack(pack.index + 1)

    pack = add_to_pack(pack, file)
    operations += (packed_file_event(pack, packing.previous, job_id),)
    if file.size > packing.limit:
        created = finalize_pack(pack, packing.previous, job_id, timestamp)
        if isinstance(created, Error):
            return created
        return replace(packing, pending=EmptyPack(pack.index + 1)), operations + (created,)
    return replace(packing, pending=pack), operations


def compare_file(
    strategy: Incremental, job_id: str, file: BackupFile
) -> FileSkippedUnchanged | StoreFile | FileVerified:
    digest = checksum(file.data)
    if strategy.previous.get(file.path) == digest:
        return FileSkippedUnchanged(job_id, file.path, digest)
    if isinstance(strategy.strategy, Full):
        return StoreFile(file, FileBackedUp(job_id, file.path, file.size, digest))
    return FileVerified(job_id, file.path, file.size, digest)


def apply_strategy(
    strategy: Incremental | Packing, job_id: str, timestamp: str, file: BackupFile
) -> tuple[Incremental | Packing, tuple[Operation, ...]] | Error:
    if isinstance(strategy, Packing):
        return pack_file(strategy, job_id, timestamp, file)
    return strategy, (compare_file(strategy, job_id, file),)


def selected_file_operations(
    event: FileSelected, operations: tuple[Operation, ...],
) -> tuple[Operation, ...]:
    # A closed, unchanged pack belongs to the preceding group's events.
    if operations and isinstance(operations[0], PackUnchanged):
        return (operations[0], event, *operations[1:])
    return (event, *operations)


def finish_job(
    strategy: DryRun | Incremental | Packing, job_id: str, timestamp: str,
    selected: int, excluded: int, total_size: int, skipped: int
) -> tuple[Operation, ...] | Error:
    if isinstance(strategy, DryRun):
        return (JobCompleted(job_id, selected, excluded),)
    if isinstance(strategy, Packing):
        pack = strategy.pending
        operations: tuple[Operation, ...] = ()
        packs = pack.index - 1
        if isinstance(pack, OpenPack):
            created = finalize_pack(pack, strategy.previous, job_id, timestamp)
            if isinstance(created, Error):
                return created
            operations = (created,)
            packs = pack.index
        counts = (job_id, selected, excluded, total_size, packs)
        if strategy.previous:
            return operations + (IncrementalPackingCompleted(*counts, skipped),)
        return operations + (PackingCompleted(*counts),)
    return (IncrementalCompleted(
        job_id, selected, excluded, total_size, skipped, len(strategy.previous)
    ),)


def event_line(event: Event) -> str:
    return json.dumps({"event": event.event, **asdict(event)}, separators=(",", ":"))


def walk_error(error: OSError) -> None:
    raise error


@dataclass(frozen=True)
class SourceFiles:
    folder: Path
    paths: tuple[str, ...]


def read_source(mount: Path, source: PurePosixPath) -> SourceFiles | Error:
    try:
        root = mount.resolve(strict=True)
        folder = root.joinpath(*source.parts).resolve(strict=True)
        if not folder.is_relative_to(root):
            return Error("source must be inside the mount")
        paths = (
            path.relative_to(folder).as_posix()
            for directory, _, names in os.walk(folder, onerror=walk_error)
            for name in names
            if (path := Path(directory, name)).is_file()
        )
        return SourceFiles(folder, tuple(sorted(paths)))
    except (OSError, RuntimeError, ValueError) as error:
        return Error(f"cannot read source directory: {error}")


def read_file(folder: Path, path: str) -> BackupFile | Error:
    try:
        return BackupFile(path, (folder / path).read_bytes())
    except OSError as error:
        return Error(f"cannot read file {path}: {error}")


def backup_folder(backup: Path, job: Job) -> Path | Error:
    try:
        root = backup.resolve()
        folder = root.joinpath(*job.destination.parts, job.id).resolve()
        if folder == root or not folder.is_relative_to(root):
            return Error("job destination must be inside the backup root")
        return folder
    except (OSError, RuntimeError, ValueError) as error:
        return Error(f"cannot resolve backup destination: {error}")


def read_destination(folder: Path | None) -> Mapping[str, str] | Error:
    if folder is None:
        return MappingProxyType({})
    try:
        mode = folder.stat().st_mode
    except FileNotFoundError:
        return MappingProxyType({})
    except OSError as error:
        return Error(f"cannot read backup destination: {error}")
    if not stat.S_ISDIR(mode):
        return Error(f"backup destination is not a directory: {folder}")
    try:
        digests = {}
        for directory, _, names in os.walk(folder, onerror=walk_error):
            for name in names:
                path = Path(directory, name)
                if path.suffix == ".tar" or path.is_symlink() or not path.is_file():
                    continue
                with path.open("rb") as content:
                    digest = hashlib.file_digest(content, "sha256").hexdigest()
                digests[path.relative_to(folder).as_posix()] = f"sha256:{digest}"
        return MappingProxyType(digests)
    except OSError as error:
        return Error(f"cannot read backup destination: {error}")


def read_existing_packs(folder: Path | None) -> Mapping[int, ExistingPack] | Error:
    if folder is None:
        return MappingProxyType({})
    try:
        paths = tuple(folder.iterdir())
    except FileNotFoundError:
        return MappingProxyType({})
    except OSError as error:
        return Error(f"cannot read backup destination: {error}")

    packs: dict[int, ExistingPack] = {}
    try:
        candidates = sorted(
            (int(match[1]), path)
            for path in paths
            if (match := PACK_NAME.fullmatch(path.name))
            and not path.is_symlink() and path.is_file()
        )
        for index, path in candidates:
            pack = parse_existing_pack(index, path.read_bytes())
            if isinstance(pack, Error):
                return pack
            packs[index] = pack
    except OSError as error:
        return Error(f"cannot read backup destination: {error}")
    return MappingProxyType(packs)


def write_backup(folder: Path, file: BackupFile) -> Error | None:
    try:
        path = folder / file.path
        parent = path.parent.resolve()
        if not parent.is_relative_to(folder):
            return Error(f"backup path must be inside the job destination: {file.path}")
        parent.mkdir(parents=True, exist_ok=True)
        staging_parent = folder.parent
        if staging_parent.stat().st_dev != parent.stat().st_dev:
            staging_parent = parent
        with tempfile.TemporaryDirectory(dir=staging_parent) as staging:
            temporary = Path(staging) / path.name
            temporary.write_bytes(file.data)
            temporary.replace(parent / path.name)
    except (OSError, RuntimeError, ValueError) as error:
        return Error(f"cannot write backup file {file.path}: {error}")
    return None


def emit_operations(operations: tuple[Operation, ...], folder: Path | None) -> Error | None:
    for operation in operations:
        if isinstance(operation, StoreFile):
            if folder is not None:
                error = write_backup(folder, operation.file)
                if error is not None:
                    return error
            print(event_line(operation.event))
        else:
            print(event_line(operation))
    return None


def run_job(job: Job, source: SourceFiles, now_local: str, folder: Path | None) -> Error | None:
    print(event_line(JobStarted(job.id, len(job.exclude))))
    strategy: DryRun | Full | Verify | Pack | Incremental | Packing = job.strategy
    if isinstance(strategy, (Full, Verify)):
        previous = read_destination(folder)
        if isinstance(previous, Error):
            return previous
        if previous:
            print(event_line(DestStateLoaded(job.id, len(previous))))
        strategy = Incremental(strategy, previous)
    if not isinstance(job.strategy, DryRun):
        print(event_line(StrategySelected(job.id, job.strategy.kind)))
    if isinstance(strategy, Pack):
        packs = read_existing_packs(folder)
        if isinstance(packs, Error):
            return packs
        for pack in packs.values():
            print(event_line(PackLoaded(job.id, pack.name, len(pack.members), pack.digest)))
        strategy = Packing(strategy.max_pack_bytes, EmptyPack(1), packs)

    selected = excluded = total_size = skipped = 0
    for path in source.paths:
        event = file_event(job, path)
        if isinstance(event, FileExcluded):
            print(event_line(event))
            excluded += 1
            continue
        selected += 1
        if isinstance(strategy, DryRun):
            print(event_line(event))
            continue

        file = read_file(source.folder, event.path)
        if isinstance(file, Error):
            print(event_line(event))
            return file
        result = apply_strategy(strategy, job.id, now_local, file)
        if isinstance(result, Error):
            print(event_line(event))
            return result
        strategy, operations = result
        if any(isinstance(operation, (FileSkippedUnchanged, PackSkipUnchanged)) for operation in operations):
            skipped += 1
        if isinstance(strategy, Packing) or not isinstance(operations[0], FileSkippedUnchanged):
            total_size += file.size
        error = emit_operations(selected_file_operations(event, operations), folder)
        if error is not None:
            return error

    completion = finish_job(strategy, job.id, now_local, selected, excluded, total_size, skipped)
    if isinstance(completion, Error):
        return completion
    return emit_operations(completion, folder)


def run(
    schedule_path: Path, mount: Path, now: str, duration: str, backup: Path | None = None
) -> Error | None:
    window = parse_window(now, duration)
    if isinstance(window, Error):
        return window
    try:
        schedule = parse_schedule(schedule_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError) as error:
        return Error(f"cannot read schedule: {error}")
    if isinstance(schedule, Error):
        return schedule
    try:
        zone = ZoneInfo(schedule.timezone)
        now_local = local_now(window, zone)
    except (ValueError, ZoneInfoNotFoundError):
        return Error(f"unknown schedule timezone: {schedule.timezone}")
    except OverflowError:
        return Error("--now falls outside the calendar in the schedule timezone")
    print(event_line(ScheduleParsed(schedule.timezone, schedule.jobs_total)))
    for job in due_jobs(schedule, window, zone):
        folder = None if backup is None else backup_folder(backup, job)
        if isinstance(folder, Error):
            return Error(f"job {job.id}: {folder.message}")
        source = read_source(mount, job.source)
        if isinstance(source, Error):
            return Error(f"job {job.id}: {source.message}")
        print(event_line(JobEligible(job.id, job.when.kind, now_local)))
        error = run_job(job, source, now_local, folder)
        if error is not None:
            return Error(f"job {job.id}: {error.message}")
    return None


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--schedule", type=Path, required=True)
    parser.add_argument("--now", required=True)
    parser.add_argument("--duration", default="24")
    parser.add_argument("--mount", type=Path, required=True)
    parser.add_argument("--backup", type=Path, help="root directory for backup destinations")
    args = parser.parse_args(argv)
    error = run(args.schedule, args.mount, args.now, args.duration, args.backup)
    if error is not None:
        print(error.message, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
