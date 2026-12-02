"""Measure file contents and build deterministic tar archives for the backup sink."""

import hashlib
from collections.abc import Iterator
from contextlib import contextmanager
from os import fstat
from pathlib import Path
from shutil import copyfileobj
from tempfile import NamedTemporaryFile
from typing import BinaryIO


def content_checksum(source: BinaryIO) -> str:
    return f"sha256:{hashlib.file_digest(source, 'sha256').hexdigest()}"


def verify_file(path: Path) -> tuple[int, str]:
    """Read a file in place and return its byte size and SHA-256 checksum."""
    with path.open("rb") as source:
        size = fstat(source.fileno()).st_size
        return size, content_checksum(source)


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
