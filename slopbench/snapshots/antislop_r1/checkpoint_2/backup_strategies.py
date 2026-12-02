"""Read file contents and stream deterministic tar archives into a checksum sink."""

import hashlib
import os
import tarfile
from collections.abc import Callable
from pathlib import Path


class ChecksumSink:
    """Measure a byte stream as the simulated destination discards it."""

    def __init__(self) -> None:
        self.size = 0
        self._digest = hashlib.sha256()

    @property
    def checksum(self) -> str:
        return f"sha256:{self._digest.hexdigest()}"

    def write(self, data: bytes) -> int:
        self._digest.update(data)
        self.size += len(data)
        return len(data)


def file_details(path: Path) -> tuple[int, str]:
    """Measure the contents read during an individual backup or verification."""
    sink = ChecksumSink()
    with path.open("rb") as stream:
        while chunk := stream.read(128 * 1024):
            sink.write(chunk)
    return sink.size, sink.checksum


class PackWriter:
    """Build one pack at a time, tracking the content bytes separately from tar bytes."""

    def __init__(self, limit: int, timestamp: str, emit: Callable[..., None]) -> None:
        self._limit = limit
        self._timestamp = timestamp
        self._emit = emit
        self._archive: tarfile.TarFile | None = None
        self._sink = ChecksumSink()
        self._content_size = 0
        self.packs = 0
        self.total_size = 0

    def add(self, path: Path, name: str) -> None:
        with path.open("rb") as stream:
            size = os.fstat(stream.fileno()).st_size
            if self._content_size + size > self._limit:
                self.finish()
            if self._archive is None:
                self._archive = tarfile.open(fileobj=self._sink, mode="w|", format=tarfile.GNU_FORMAT)

            # TarInfo defaults to zero ownership and time, and empty owner names.
            entry = tarfile.TarInfo(name)
            entry.mode = 0o644
            entry.size = size
            self._archive.addfile(entry, stream)

        self._content_size += size
        self.total_size += size
        self._emit("FILE_PACKED", pack_id=self.packs + 1, path=name, size=size)
        if size > self._limit:
            self.finish()

    def finish(self) -> None:
        """Finalize the open pack, if any, and report its tar checksum."""
        if self._archive is None:
            return
        self._archive.close()
        self.packs += 1
        self._emit(
            "PACK_CREATED",
            name=f"pack-{self.packs}.tar",
            size=self._content_size,
            timestamp=self._timestamp,
            checksum=self._sink.checksum,
            tar_size=self._sink.size,
        )
        self._archive = None
        self._sink = ChecksumSink()
        self._content_size = 0
