"""Measure file contents and build deterministic tar archives for the backup sink."""

import hashlib
import tarfile
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from os import fstat
from pathlib import Path
from shutil import copyfileobj
from tempfile import NamedTemporaryFile
from typing import BinaryIO


def verify_file(path: Path) -> tuple[int, str]:
    """Read a file in place and return its byte size and SHA-256 checksum."""
    with path.open("rb") as source:
        size = fstat(source.fileno()).st_size
        digest = hashlib.file_digest(source, "sha256")
    return size, f"sha256:{digest.hexdigest()}"


class BackupSink:
    """Count and hash bytes as they are written to an optional output stream."""

    def __init__(self, output: BinaryIO | None = None) -> None:
        self.output = output
        self.size = 0
        self.digest = hashlib.sha256()

    def write(self, data: bytes) -> int:
        if self.output is not None:
            self.output.write(data)
        self.digest.update(data)
        self.size += len(data)
        return len(data)

    def tell(self) -> int:
        return self.size


@contextmanager
def open_backup_sink(destination: Path | None) -> Iterator[BackupSink]:
    """Publish a backup only after its entire contents have been written."""
    if destination is None:
        yield BackupSink()
        return

    destination.parent.mkdir(parents=True, exist_ok=True)
    output = NamedTemporaryFile(dir=destination.parent, delete=False)
    temporary_path = Path(output.name)
    try:
        with output:
            yield BackupSink(output)
        temporary_path.replace(destination)
    finally:
        temporary_path.unlink(missing_ok=True)


def backup_file(path: Path, destination: Path | None = None) -> tuple[int, str]:
    """Copy one file and report the size and checksum of the bytes transferred."""
    with path.open("rb") as source, open_backup_sink(destination) as sink:
        copyfileobj(source, sink)
    return sink.size, f"sha256:{sink.digest.hexdigest()}"


class PackWriter:
    """Build sequential GNU tar archives using a limit on file content bytes."""

    def __init__(
        self,
        directory: Path,
        limit: int,
        timestamp: str,
        destination: Path | None = None,
        pending_pack: ExitStack | None = None,
    ) -> None:
        self.directory = directory
        self.limit = limit
        self.timestamp = timestamp
        self.destination = destination
        self.pending_pack = pending_pack if pending_pack is not None else ExitStack()
        self.count = 0
        self.content_size = 0
        self.total_size = 0
        self.sink: BackupSink | None = None
        self.archive: tarfile.TarFile | None = None

    def add(self, path: str) -> Iterator[tuple[str, dict[str, str | int]]]:
        """Pack a selected path, emitting rollover events in file order."""
        with (self.directory / path).open("rb") as source:
            size = fstat(source.fileno()).st_size
            if self.content_size + size > self.limit:
                yield from self.finish()
            if self.archive is None:
                name = f"pack-{self.count + 1}.tar"
                target = self.destination / name if self.destination is not None else None
                self.sink = self.pending_pack.enter_context(open_backup_sink(target))
                self.archive = self.pending_pack.enter_context(
                    tarfile.open(name=name, fileobj=self.sink, mode="w", format=tarfile.GNU_FORMAT)
                )
            entry = tarfile.TarInfo(path)
            entry.size = size
            entry.mtime, entry.mode = 0, 0o644
            entry.uid, entry.gid = 0, 0
            entry.uname, entry.gname = "", ""
            self.archive.addfile(entry, source)

        self.content_size += size
        self.total_size += size
        yield "FILE_PACKED", {"path": path, "size": size, "pack_id": self.count + 1}
        if size > self.limit:
            yield from self.finish()

    def finish(self) -> Iterator[tuple[str, dict[str, str | int]]]:
        """Close an open pack and report its final checksum and sizes."""
        if self.sink is None:
            return
        self.pending_pack.close()
        self.count += 1
        fields = {
            "name": f"pack-{self.count}.tar",
            "size": self.content_size,
            "timestamp": self.timestamp,
            "checksum": f"sha256:{self.sink.digest.hexdigest()}",
            "tar_size": self.sink.size,
        }
        self.archive = None
        self.content_size = 0
        self.sink = None
        yield "PACK_CREATED", fields
