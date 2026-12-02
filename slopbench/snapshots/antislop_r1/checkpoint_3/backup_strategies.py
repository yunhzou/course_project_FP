"""Stream deterministic tar archives and report their sizes and checksums."""

import os
import tarfile
from collections.abc import Callable
from contextlib import AbstractContextManager, ExitStack
from pathlib import Path
from types import TracebackType

from backup_destination import backup_output
from backup_files import ChecksumSink
from backup_files import file_details as file_details


class PackWriter(AbstractContextManager["PackWriter"]):
    """Build one pack at a time, tracking the content bytes separately from tar bytes."""

    def __init__(
        self, limit: int, timestamp: str, emit: Callable[..., None], destination: Path | None = None
    ) -> None:
        self._limit = limit
        self._timestamp = timestamp
        self._emit = emit
        self._destination = destination
        self._resources = ExitStack()
        self._archive: tarfile.TarFile | None = None
        self._sink = ChecksumSink()
        self._content_size = 0
        self.packs = 0
        self.total_size = 0

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        if exc_type is None:
            self.finish()
        else:
            self._resources.__exit__(exc_type, exc, traceback)

    def add(self, path: Path, name: str) -> None:
        with path.open("rb") as stream:
            size = os.fstat(stream.fileno()).st_size
            if self._content_size + size > self._limit:
                self.finish()
            if self._archive is None:
                if self._destination is not None:
                    path = self._destination / f"pack-{self.packs + 1}.tar"
                    self._sink = ChecksumSink(self._resources.enter_context(backup_output(path)))
                self._archive = self._resources.enter_context(
                    tarfile.open(fileobj=self._sink, mode="w|", format=tarfile.GNU_FORMAT)
                )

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
        self._resources.close()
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
