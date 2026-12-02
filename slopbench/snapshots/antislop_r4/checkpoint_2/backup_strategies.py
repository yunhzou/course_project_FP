"""Measure file contents and build deterministic tar archives for the backup sink."""

import hashlib
import tarfile
from collections.abc import Iterator
from os import fstat
from pathlib import Path
from shutil import copyfileobj


def verify_file(path: Path) -> tuple[int, str]:
    """Read a file in place and return its byte size and SHA-256 checksum."""
    with path.open("rb") as source:
        size = fstat(source.fileno()).st_size
        digest = hashlib.file_digest(source, "sha256")
    return size, f"sha256:{digest.hexdigest()}"


class BackupSink:
    """Count and hash bytes sent to the ignored destination."""

    def __init__(self) -> None:
        self.size = 0
        self.digest = hashlib.sha256()

    def write(self, data: bytes) -> int:
        self.digest.update(data)
        self.size += len(data)
        return len(data)


def backup_file(path: Path) -> tuple[int, str]:
    """Copy one file to the backup sink and report the bytes transferred."""
    sink = BackupSink()
    with path.open("rb") as source:
        copyfileobj(source, sink)
    return sink.size, f"sha256:{sink.digest.hexdigest()}"


class PackWriter:
    """Build sequential GNU tar archives using a limit on file content bytes."""

    def __init__(self, directory: Path, limit: int, timestamp: str) -> None:
        self.directory = directory
        self.limit = limit
        self.timestamp = timestamp
        self.count = 0
        self.content_size = 0
        self.total_size = 0
        self.sink = BackupSink()
        self.archive: tarfile.TarFile | None = None

    def add(self, path: str) -> Iterator[tuple[str, dict[str, str | int]]]:
        """Pack a selected path, emitting rollover events in file order."""
        with (self.directory / path).open("rb") as source:
            size = fstat(source.fileno()).st_size
            if self.content_size + size > self.limit:
                yield from self.finish()
            if self.archive is None:
                self.archive = tarfile.open(
                    name=f"pack-{self.count + 1}.tar",
                    fileobj=self.sink,
                    mode="w|",
                    format=tarfile.GNU_FORMAT,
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
        if self.archive is None:
            return
        self.archive.close()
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
        self.sink = BackupSink()
        yield "PACK_CREATED", fields
