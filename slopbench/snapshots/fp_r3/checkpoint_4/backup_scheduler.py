"""Evaluate a backup schedule and report each run as JSON Lines."""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import io
import json
import os
import re
import sys
import tarfile
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
from enum import Enum, IntEnum
from fractions import Fraction
from pathlib import Path, PurePosixPath
from types import MappingProxyType
from typing import ClassVar, Iterator
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml


@dataclass(frozen=True)
class Error:
    message: str


class Kind(Enum):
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

    def on(self, day: date) -> datetime:
        return datetime.combine(day, self.at)


@dataclass(frozen=True)
class Weekly:
    at: time
    days: frozenset[Weekday]
    kind: ClassVar[Kind] = Kind.WEEKLY

    def on(self, day: date) -> datetime | None:
        if Weekday(day.weekday()) in self.days:
            return datetime.combine(day, self.at)
        return None


@dataclass(frozen=True)
class Once:
    at: datetime
    kind: ClassVar[Kind] = Kind.ONCE


@dataclass(frozen=True)
class Exclusion:
    pattern: str
    regex: re.Pattern[str]


class FileOperation(Enum):
    FULL = "full"
    VERIFY = "verify"

    @property
    def event(self) -> str:
        return {
            FileOperation.FULL: "FILE_BACKED_UP",
            FileOperation.VERIFY: "FILE_VERIFIED",
        }[self]


@dataclass(frozen=True)
class DryRun:
    pass


@dataclass(frozen=True)
class Pack:
    max_bytes: int
    kind: ClassVar[str] = "pack"


Strategy = DryRun | FileOperation | Pack


@dataclass(frozen=True)
class Job:
    id: str
    when: Daily | Weekly | Once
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


class ScheduleLoader(yaml.SafeLoader):
    def resolve(self, kind, value, implicit):
        tag = super().resolve(kind, value, implicit)
        if tag == "tag:yaml.org,2002:timestamp" or (
            tag == "tag:yaml.org,2002:int" and re.fullmatch(r"\d{2}:\d{2}", value)
        ):
            return "tag:yaml.org,2002:str"
        return tag


def parse_timestamp(raw: object) -> datetime | Error:
    if not isinstance(raw, str) or not re.search(r"[Tt ]\d", raw):
        return Error("expected an ISO 8601 timestamp")
    try:
        return datetime.fromisoformat(raw).replace(second=0, microsecond=0)
    except ValueError:
        return Error("expected an ISO 8601 timestamp")


def parse_window(now: str, duration: str) -> Window | Error:
    timestamp = parse_timestamp(now)
    if isinstance(timestamp, Error) or timestamp.tzinfo is None:
        return Error("--now must be an ISO 8601 timestamp with a timezone")
    try:
        hours = Decimal(duration)
    except InvalidOperation:
        return Error("--duration must be a finite nonnegative number")
    if not hours.is_finite() or hours < 0:
        return Error("--duration must be a finite nonnegative number")
    if hours > date.max.toordinal() * 24:
        return Error("simulation window is outside the supported date range")
    try:
        start = timestamp.astimezone(UTC).replace(second=0, microsecond=0)
        end = start + timedelta(minutes=int(Fraction(hours) * 60))
    except OverflowError:
        return Error("simulation window is outside the supported date range")
    return Window(start, end)


def parse_trigger(raw: object) -> Daily | Weekly | Once | Error:
    if not isinstance(raw, dict):
        return Error("when must be a mapping")
    try:
        kind = Kind(raw.get("kind"))
    except ValueError:
        return Error("when.kind must be daily, weekly, or once")
    at = raw.get("at")
    if kind is Kind.ONCE:
        timestamp = parse_timestamp(at)
        if isinstance(timestamp, Error) or timestamp.tzinfo is not None:
            return Error("when.at must be an ISO 8601 timestamp without a timezone")
        return Once(timestamp)
    if not isinstance(at, str) or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", at):
        return Error("when.at must be a 24-hour time in HH:MM format")
    at_time = time.fromisoformat(at)
    if kind is Kind.DAILY:
        return Daily(at_time)
    days = raw.get("days")
    if not isinstance(days, list) or any(not isinstance(day, str) for day in days):
        return Error("when.days must be a list of three-letter weekday names")
    try:
        return Weekly(at_time, frozenset(Weekday[day.upper()] for day in days))
    except KeyError:
        return Error("when.days must contain only Mon, Tue, Wed, Thu, Fri, Sat, or Sun")


GLOB_TOKENS = re.compile(r"(?<![^/])\*\*/|\*+|\?|\[!?\]?[^\]]*\]|.", re.DOTALL)


def glob_fragment(token: str) -> str:
    if token == "**/":
        return "(?:[^/]+/)*"
    if token == "*":
        return "[^/]*"
    if token == "?":
        return "[^/]"
    if token.startswith("**"):
        return ".*"
    if token.startswith("["):
        # Keep fnmatch's class and range handling, with a separate slash guard.
        translated = fnmatch.translate(token).rsplit("\\", 1)[0]
        return "(?!/)" + translated
    return re.escape(token)


def compile_exclusion(pattern: str) -> Exclusion:
    expression = "".join(glob_fragment(token) for token in GLOB_TOKENS.findall(pattern))
    return Exclusion(pattern, re.compile(expression, re.DOTALL))


def parse_strategy(raw: object) -> FileOperation | Pack | Error:
    if not isinstance(raw, dict):
        return Error("strategy must be a mapping")
    options = raw.get("options", {})
    if not isinstance(options, dict):
        return Error("strategy.options must be a mapping")
    kind = raw.get("kind")
    if kind == Pack.kind:
        limit = options.get("max_pack_bytes", 1048576)
        if type(limit) is not int or limit < 0:
            return Error("strategy.options.max_pack_bytes must be a nonnegative integer")
        return Pack(limit)
    try:
        return FileOperation(kind)
    except ValueError:
        return Error("strategy.kind must be full, pack, or verify")


def parse_job(raw: object) -> Job | DisabledJob | Error:
    if not isinstance(raw, dict):
        return Error("job must be a mapping")
    job_id = raw.get("id")
    if not isinstance(job_id, str):
        return Error("id must be a string")
    if not job_id or job_id in (".", "..") or "/" in job_id or "\0" in job_id:
        return Error("id must be a single directory name")
    enabled = raw.get("enabled", True)
    if not isinstance(enabled, bool):
        return Error("enabled must be a boolean")
    trigger = parse_trigger(raw.get("when"))
    if isinstance(trigger, Error):
        return trigger
    source = raw.get("source")
    if not isinstance(source, str) or not source.startswith("mount://"):
        return Error("source must start with mount://")
    relative = PurePosixPath(source.removeprefix("mount://"))
    if relative.is_absolute() or "\0" in source:
        return Error("source must be a relative path within the mount")
    destination = raw.get("destination")
    if not isinstance(destination, str) or not destination.startswith("backup://"):
        return Error("destination must start with backup://")
    target = PurePosixPath(destination.removeprefix("backup://"))
    if target.is_absolute() or ".." in target.parts or "\0" in destination:
        return Error("destination must be a relative path within the backup directory")
    patterns = raw.get("exclude", [])
    if not isinstance(patterns, list) or any(not isinstance(pattern, str) for pattern in patterns):
        return Error("exclude must be a list of glob strings")
    tags = raw.get("tags", [])
    if not isinstance(tags, list) or any(not isinstance(tag, str) for tag in tags):
        return Error("tags must be a list of strings")
    strategy = parse_strategy(raw["strategy"]) if "strategy" in raw else DryRun()
    if isinstance(strategy, Error):
        return strategy
    if not enabled:
        return DisabledJob(job_id)
    return Job(job_id, trigger, relative, target, tuple(map(compile_exclusion, patterns)), strategy)


def parse_schedule(document: str) -> Schedule | Error:
    try:
        raw = yaml.load(document, Loader=ScheduleLoader)
    except yaml.YAMLError as error:
        return Error(str(error))
    if not isinstance(raw, dict) or type(raw.get("version")) is not int or raw["version"] != 1:
        return Error("schedule must be a mapping with version: 1")
    zone_name = raw.get("timezone", "UTC")
    if not isinstance(zone_name, str):
        return Error("timezone must be an IANA timezone name")
    try:
        zone = ZoneInfo(zone_name)
    except (ValueError, ZoneInfoNotFoundError):
        return Error(f"unknown timezone {zone_name!r}")
    if not isinstance(raw.get("jobs"), list):
        return Error("jobs must be a list")
    jobs = tuple(map(parse_job, raw["jobs"]))
    for index, job in enumerate(jobs, start=1):
        if isinstance(job, Error):
            return Error(f"job {index}: {job.message}")
    return Schedule(zone, tuple(job for job in jobs if not isinstance(job, Error)))


def local_instants(wall_time: datetime, zone: ZoneInfo) -> Iterator[datetime]:
    # Round-trip to skip nonexistent wall times and consider both DST folds.
    for fold in (0, 1):
        try:
            instant = wall_time.replace(tzinfo=zone, fold=fold).astimezone(UTC)
            local = instant.astimezone(zone)
        except OverflowError:
            continue
        if local.replace(tzinfo=None) == wall_time and local.fold == fold:
            yield instant.replace(second=0, microsecond=0)


def wall_times(trigger: Daily | Weekly | Once, window: Window) -> Iterator[datetime]:
    if isinstance(trigger, Once):
        yield trigger.at
        return
    if isinstance(trigger, Weekly) and not trigger.days:
        return
    # IANA UTC offsets are less than a day in magnitude.
    first_day = max(date.min.toordinal(), window.start.date().toordinal() - 1)
    last_day = min(date.max.toordinal(), window.end.date().toordinal() + 1)
    for ordinal in range(first_day, last_day + 1):
        wall_time = trigger.on(date.fromordinal(ordinal))
        if wall_time is not None:
            yield wall_time


def eligible_jobs(schedule: Schedule, window: Window) -> Iterator[Job]:
    active_jobs = (job for job in schedule.jobs if isinstance(job, Job))
    for job in sorted(active_jobs, key=lambda job: job.id):
        if any(
            window.start <= instant <= window.end
            for wall_time in wall_times(job.when, window)
            for instant in local_instants(wall_time, schedule.timezone)
        ):
            yield job


def json_line(event: str, **fields: str | int) -> str:
    return json.dumps({"event": event, **fields}, separators=(",", ":"))


def matching_exclusion(path: str, exclusions: tuple[Exclusion, ...]) -> Exclusion | None:
    return next((rule for rule in exclusions if rule.regex.fullmatch(path)), None)


@dataclass(frozen=True)
class Selected:
    path: str

    def event(self, job_id: str) -> str:
        return json_line("FILE_SELECTED", job_id=job_id, path=self.path)


@dataclass(frozen=True)
class Excluded:
    path: str
    rule: Exclusion

    def event(self, job_id: str) -> str:
        return json_line("FILE_EXCLUDED", job_id=job_id, path=self.path, pattern=self.rule.pattern)


def classify_files(job: Job, paths: tuple[str, ...]) -> Iterator[Selected | Excluded]:
    for path in sorted(paths):
        rule = matching_exclusion(path, job.exclusions)
        yield Selected(path) if rule is None else Excluded(path, rule)


def format_local_minute(local: datetime) -> str:
    # Some historical IANA offsets include seconds, which the event format omits.
    offset = local.utcoffset()
    assert offset is not None
    offset_minutes = int(offset / timedelta(minutes=1))
    return local.replace(
        second=0,
        microsecond=0,
        tzinfo=timezone(timedelta(minutes=offset_minutes)),
    ).isoformat()


def job_start_events(job: Job, now_local: datetime) -> Iterator[str]:
    yield json_line(
        "JOB_ELIGIBLE",
        job_id=job.id,
        kind=job.when.kind.value,
        now_local=format_local_minute(now_local),
    )
    yield json_line("JOB_STARTED", job_id=job.id, exclude_count=len(job.exclusions))


def checksum(data: bytes) -> str:
    return f"sha256:{hashlib.sha256(data).hexdigest()}"


@dataclass(frozen=True)
class FileContent:
    path: str
    data: bytes

    @property
    def size(self) -> int:
        return len(self.data)


@dataclass(frozen=True)
class BackupOutput:
    file: FileContent
    event: str


@dataclass(frozen=True)
class UnchangedPack:
    event: str


Output = str | BackupOutput | UnchangedPack


@dataclass(frozen=True)
class PackMember:
    size: int
    digest: str


@dataclass(frozen=True)
class LoadedPack:
    name: str
    digest: str
    size: int
    files_total: int
    members: Mapping[str, PackMember]


def parse_pack(file: FileContent) -> LoadedPack | Error:
    members: list[tuple[str, PackMember]] = []
    try:
        with tarfile.open(fileobj=io.BytesIO(file.data), mode="r:") as archive:
            for entry in archive:
                if entry.isfile():
                    stream = archive.extractfile(entry)
                    assert stream is not None
                    with stream:
                        digest = hashlib.file_digest(stream, "sha256").hexdigest()
                    members.append((entry.name, PackMember(entry.size, f"sha256:{digest}")))
    except (tarfile.TarError, OSError, ValueError, EOFError) as error:
        return Error(f"{file.path}: {error}")
    return LoadedPack(
        file.path, checksum(file.data), sum(member.size for _, member in members),
        len(members), MappingProxyType(dict(members)),
    )


@dataclass(frozen=True)
class PackEntry:
    file: FileContent
    previous: PackEntry | None

    def __iter__(self) -> Iterator[FileContent]:
        entry: PackEntry | None = self
        while entry is not None:
            yield entry.file
            entry = entry.previous


@dataclass(frozen=True)
class OpenPack:
    entries: PackEntry
    size: int
    files_total: int
    skipped: int


def pack_member_event(
    job_id: str, pack_id: int, file: FileContent, member: PackMember | None,
) -> tuple[str, int]:
    fields = {"job_id": job_id, "pack_id": pack_id, "path": file.path, "size": file.size}
    if member is not None and file.size == member.size and checksum(file.data) == member.digest:
        return json_line("PACK_SKIP_UNCHANGED", **fields, hash=member.digest), 1
    return json_line("FILE_PACKED", **fields), 0


def pack_archive(index: int, pack: OpenPack) -> FileContent:
    with io.BytesIO() as buffer:
        with tarfile.open(fileobj=buffer, mode="w", format=tarfile.GNU_FORMAT) as archive:
            for file in reversed(tuple(pack.entries)):
                entry = tarfile.TarInfo(file.path)
                entry.size = file.size
                entry.mtime = 0
                entry.mode = 0o644
                entry.uid = entry.gid = 0
                entry.uname = entry.gname = ""
                archive.addfile(entry, io.BytesIO(file.data))
        return FileContent(f"pack-{index}.tar", buffer.getvalue())


def finalize_pack(
    job_id: str, index: int, pack: OpenPack, timestamp: str, previous: LoadedPack | None,
) -> BackupOutput | UnchangedPack:
    if previous is not None and pack.skipped == pack.files_total == previous.files_total:
        return UnchangedPack(json_line(
            "PACK_UNCHANGED", job_id=job_id, name=previous.name, checksum=previous.digest,
        ))

    file = pack_archive(index, pack)
    fields = {
        "job_id": job_id, "name": file.path, "size": pack.size, "timestamp": timestamp,
        "checksum": checksum(file.data), "tar_size": file.size,
    }
    event = (
        json_line("PACK_CREATED", **fields) if previous is None
        else json_line("PACK_UPDATED", **fields, old_size=previous.size, old_checksum=previous.digest)
    )
    return BackupOutput(file, event)


@dataclass(frozen=True)
class PackRun:
    job_id: str
    limit: int
    timestamp: str
    previous: Mapping[int, LoadedPack]
    completed: int = 0
    current: OpenPack | None = None
    total_size: int = 0
    skipped: int = 0

    def add(self, file: FileContent) -> tuple[PackRun, tuple[Output, ...]]:
        run = self
        before = None
        if run.current is not None and run.current.size + file.size > run.limit:
            run, before = run.finish()

        selected = Selected(file.path).event(run.job_id)
        if isinstance(before, UnchangedPack):
            events = (before, selected)
        else:
            events = (selected,) if before is None else (selected, before)

        pack_id = run.completed + 1
        previous = run.previous.get(pack_id)
        member = previous.members.get(file.path) if previous is not None else None
        packed, skipped = pack_member_event(run.job_id, pack_id, file, member)

        current = run.current
        entries = PackEntry(file, current.entries if current is not None else None)
        size = (current.size if current is not None else 0) + file.size
        pack = OpenPack(
            entries, size,
            (current.files_total if current is not None else 0) + 1,
            (current.skipped if current is not None else 0) + skipped,
        )
        run = replace(
            run, current=pack, total_size=run.total_size + file.size, skipped=run.skipped + skipped,
        )
        if size > run.limit:
            run, after = run.finish()
            assert after is not None
            return run, (*events, packed, after)
        return run, (*events, packed)

    def finish(self) -> tuple[PackRun, BackupOutput | UnchangedPack | None]:
        if self.current is None:
            return self, None
        index = self.completed + 1
        output = finalize_pack(self.job_id, index, self.current, self.timestamp, self.previous.get(index))
        return replace(self, completed=index, current=None), output


@dataclass(frozen=True)
class FileRun:
    job_id: str
    operation: FileOperation
    destination_state: Mapping[str, str]
    total_size: int = 0
    skipped: int = 0

    def add(self, file: FileContent) -> tuple[FileRun, tuple[Output, ...]]:
        digest = checksum(file.data)
        if self.destination_state.get(file.path) == digest:
            event = json_line("FILE_SKIPPED_UNCHANGED", job_id=self.job_id, path=file.path, hash=digest)
            return replace(self, skipped=self.skipped + 1), (event,)
        event = json_line(
            self.operation.event, job_id=self.job_id, path=file.path, size=file.size, checksum=digest,
        )
        output = BackupOutput(file, event) if self.operation is FileOperation.FULL else event
        return replace(self, total_size=self.total_size + file.size), (output,)


@dataclass(frozen=True)
class DryRunState:
    destination_state: Mapping[str, str]


Run = DryRunState | FileRun | PackRun


def job_ready_events(job: Job, run: Run) -> Iterator[str]:
    if isinstance(run, (DryRunState, FileRun)) and run.destination_state:
        yield json_line("DEST_STATE_LOADED", job_id=job.id, files_total=len(run.destination_state))
    if isinstance(run, FileRun):
        yield json_line("STRATEGY_SELECTED", job_id=job.id, kind=run.operation.value)
    if isinstance(run, PackRun):
        yield json_line("STRATEGY_SELECTED", job_id=job.id, kind=Pack.kind)
        for pack_id in sorted(run.previous):
            pack = run.previous[pack_id]
            yield json_line(
                "PACK_LOADED", job_id=job.id, name=pack.name,
                files_total=pack.files_total, checksum=pack.digest,
            )


def job_end_events(
    job_id: str,
    files: tuple[Selected | Excluded, ...],
    run: Run,
) -> Iterator[Output]:
    excluded = sum(isinstance(file, Excluded) for file in files)
    summary = {"job_id": job_id, "selected": len(files) - excluded, "excluded": excluded}
    if isinstance(run, FileRun):
        summary = {
            **summary,
            "total_size": run.total_size,
            "files_skipped_unchanged": run.skipped,
            "dest_state_files": len(run.destination_state),
        }
    if isinstance(run, PackRun):
        pack, output = run.finish()
        if output is not None:
            yield output
        summary = {**summary, "total_size": pack.total_size, "packs": pack.completed}
        if pack.previous:
            summary = {**summary, "files_skipped_unchanged": pack.skipped, "dest_state_files": 0}
    yield json_line("JOB_COMPLETED", **summary)


def raise_walk_error(error: OSError) -> None:
    raise error


@dataclass(frozen=True)
class Source:
    root: Path
    paths: tuple[str, ...]


def files_below(root: Path) -> Iterator[Path]:
    for directory, _, names in os.walk(root, onerror=raise_walk_error):
        for name in names:
            path = Path(directory, name)
            if path.is_file():
                yield path


def read_source(
    mount: Path, relative: PurePosixPath, backup: Path | None, destination: Path | None,
) -> Source | Error:
    try:
        root = mount.resolve()
        source = root.joinpath(*relative.parts).resolve()
        if not source.is_relative_to(root):
            return Error(f"source {relative} resolves outside the mount")
        excluded = tuple(
            path for path in (backup, destination)
            if path is not None and path != source and path.is_relative_to(source)
        )
        paths = tuple(
            path.relative_to(source).as_posix()
            for path in files_below(source)
            if not any(path.is_relative_to(directory) for directory in excluded)
        )
        return Source(source, paths)
    except (OSError, RuntimeError) as error:
        return Error(str(error))


def read_file(source: Source, selection: Selected) -> FileContent | Error:
    try:
        return FileContent(selection.path, (source.root / selection.path).read_bytes())
    except OSError as error:
        return Error(str(error))


def backup_directory(root: Path, job: Job) -> Path | Error:
    try:
        directory = root.joinpath(*job.destination.parts, job.id).resolve()
        if not directory.is_relative_to(root) or directory == root:
            return Error(f"destination {job.destination} resolves outside the backup directory")
        return directory
    except (OSError, RuntimeError) as error:
        return Error(str(error))


def file_checksum(path: Path) -> str:
    with path.open("rb") as stream:
        return f"sha256:{hashlib.file_digest(stream, 'sha256').hexdigest()}"


def load_destination(destination: Path | None) -> Mapping[str, str] | Error:
    try:
        if destination is None or not destination.exists():
            return MappingProxyType({})
        return MappingProxyType({
            path.relative_to(destination).as_posix(): file_checksum(path)
            for path in files_below(destination)
            if not path.is_symlink() and path.suffix != ".tar"
        })
    except OSError as error:
        return Error(str(error))


def load_packs(destination: Path | None) -> Mapping[int, LoadedPack] | Error:
    if destination is None:
        return MappingProxyType({})
    try:
        paths = tuple(destination.iterdir())
    except FileNotFoundError:
        return MappingProxyType({})
    except OSError as error:
        return Error(str(error))

    packs: dict[int, LoadedPack] = {}
    try:
        for path in paths:
            match = re.fullmatch(r"pack-([1-9][0-9]*)\.tar", path.name)
            if match is None or path.is_symlink() or not path.is_file():
                continue
            pack = parse_pack(FileContent(path.name, path.read_bytes()))
            if isinstance(pack, Error):
                return pack
            packs[int(match[1])] = pack
    except OSError as error:
        return Error(str(error))
    return MappingProxyType(packs)


def load_run(job: Job, now: datetime, destination: Path | None) -> Run | Error:
    strategy = job.strategy
    if isinstance(strategy, Pack):
        packs = load_packs(destination)
        if isinstance(packs, Error):
            return packs
        timestamp = now.astimezone(UTC).isoformat().replace("+00:00", "Z")
        return PackRun(job.id, strategy.max_bytes, timestamp, packs)
    state = load_destination(destination)
    if isinstance(state, Error):
        return state
    if isinstance(strategy, DryRun):
        return DryRunState(state)
    return FileRun(job.id, strategy, state)


def write_backup(destination: Path, file: FileContent) -> None:
    target = destination / file.path
    parent = target.parent.resolve()
    if not parent.is_relative_to(destination):
        raise OSError(f"backup path {file.path} resolves outside the job destination")
    parent.mkdir(parents=True, exist_ok=True)
    stream = tempfile.NamedTemporaryFile(dir=parent, delete=False)
    temporary = Path(stream.name)
    try:
        with stream:
            stream.write(file.data)
        temporary.replace(parent / target.name)
    finally:
        temporary.unlink(missing_ok=True)


def emit(output: Output, destination: Path | None) -> Error | None:
    if isinstance(output, BackupOutput):
        try:
            if destination is not None:
                write_backup(destination, output.file)
        except (OSError, RuntimeError) as error:
            return Error(str(error))
    print(output if isinstance(output, str) else output.event)
    return None


def run_job(
    job: Job, now_local: datetime, now: datetime, source: Source, destination: Path | None,
) -> Error | None:
    for event in job_start_events(job, now_local):
        print(event)

    run = load_run(job, now, destination)
    if isinstance(run, Error):
        return run
    for event in job_ready_events(job, run):
        print(event)

    files = tuple(classify_files(job, source.paths))
    for selection in files:
        if isinstance(selection, Excluded) or isinstance(run, DryRunState):
            print(selection.event(job.id))
            continue
        if isinstance(run, FileRun):
            print(selection.event(job.id))
        file = read_file(source, selection)
        if isinstance(file, Error):
            if isinstance(run, PackRun):
                print(selection.event(job.id))
            return file
        run, outputs = run.add(file)
        for output in outputs:
            if (error := emit(output, destination)) is not None:
                return error
    for output in job_end_events(job.id, files, run):
        if (error := emit(output, destination)) is not None:
            return error
    return None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--schedule", required=True, type=Path)
    parser.add_argument("--now", required=True)
    parser.add_argument("--duration", default="24")
    parser.add_argument("--mount", required=True, type=Path)
    parser.add_argument("--backup", type=Path, help="root directory for backup destinations")
    args = parser.parse_args()

    window = parse_window(args.now, args.duration)
    if isinstance(window, Error):
        parser.error(window.message)
    try:
        document = args.schedule.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        parser.error(str(error))
    schedule = parse_schedule(document)
    if isinstance(schedule, Error):
        parser.error(schedule.message)

    try:
        backup = args.backup.resolve() if args.backup is not None else None
    except (OSError, RuntimeError) as error:
        parser.error(str(error))

    print(json_line("SCHEDULE_PARSED", timezone=schedule.timezone.key, jobs_total=len(schedule.jobs)))
    try:
        now_local = window.start.astimezone(schedule.timezone)
    except OverflowError:
        parser.error("--now is outside the supported date range in the schedule timezone")
    for job in eligible_jobs(schedule, window):
        destination = backup_directory(backup, job) if backup is not None else None
        if isinstance(destination, Error):
            parser.error(f"{job.id}: {destination.message}")
        source = read_source(args.mount, job.source, backup, destination)
        if isinstance(source, Error):
            parser.error(f"{job.id}: {source.message}")
        result = run_job(job, now_local, window.start, source, destination)
        if isinstance(result, Error):
            parser.error(f"{job.id}: {result.message}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
