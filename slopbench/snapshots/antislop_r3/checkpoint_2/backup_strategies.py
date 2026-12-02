"""Process selected files and stream backup output to the ignored sink."""

import hashlib
import os
import shutil
import tarfile
from collections.abc import Callable
from pathlib import Path


class ChecksumSink:
    """Measure and hash output as it is written, without retaining the bytes."""

    def __init__(self) -> None:
        self._digest = hashlib.sha256()
        self.size = 0

    def write(self, data: bytes) -> int:
        self._digest.update(data)
        size = len(data)
        self.size += size
        return size

    @property
    def checksum(self) -> str:
        return f"sha256:{self._digest.hexdigest()}"


class IndividualBackup:
    """Copy or verify files individually and measure the selected content."""

    def __init__(self, root: Path, kind: str, emit: Callable[..., None]) -> None:
        self.root = root
        self.kind = kind
        self.emit = emit
        self.total_size = 0

    def process(self, path: str) -> None:
        with (self.root / path).open("rb") as source:
            if self.kind == "full":
                sink = ChecksumSink()
                shutil.copyfileobj(source, sink)
                size, checksum = sink.size, sink.checksum
                event = "FILE_BACKED_UP"
            else:
                size = os.fstat(source.fileno()).st_size
                checksum = f"sha256:{hashlib.file_digest(source, 'sha256').hexdigest()}"
                event = "FILE_VERIFIED"

        self.total_size += size
        self.emit(event, path=path, size=size, checksum=checksum)

    def finish(self) -> dict[str, int]:
        return {"total_size": self.total_size}


class PackBackup:
    """Write sequential GNU tar archives limited by their unpadded content size."""

    def __init__(
        self, root: Path, limit: int, timestamp: str, emit: Callable[..., None]
    ) -> None:
        self.root = root
        self.limit = limit
        self.timestamp = timestamp
        self.emit = emit
        self.total_size = 0
        self.packs = 0
        self._pack_size = 0
        self._sink: ChecksumSink
        self._archive: tarfile.TarFile | None = None

    def process(self, path: str) -> None:
        with (self.root / path).open("rb") as source:
            size = os.fstat(source.fileno()).st_size
            if self._archive is not None and self._pack_size + size > self.limit:
                self._finalize_pack()
            if self._archive is None:
                self._sink = ChecksumSink()
                self._archive = tarfile.open(
                    mode="w|", fileobj=self._sink, format=tarfile.GNU_FORMAT
                )

            entry = tarfile.TarInfo(path)
            entry.size = size
            entry.mtime = entry.uid = entry.gid = 0
            entry.mode = 0o644
            entry.uname = entry.gname = ""
            self._archive.addfile(entry, source)

        self._pack_size += size
        self.total_size += size
        self.emit("FILE_PACKED", path=path, size=size, pack_id=self.packs + 1)
        if size > self.limit:
            self._finalize_pack()

    def finish(self) -> dict[str, int]:
        self._finalize_pack()
        return {"packs": self.packs, "total_size": self.total_size}

    def _finalize_pack(self) -> None:
        if self._archive is None:
            return
        self._archive.close()
        self._archive = None
        self.packs += 1
        self.emit(
            "PACK_CREATED",
            name=f"pack-{self.packs}.tar",
            size=self._pack_size,
            timestamp=self.timestamp,
            checksum=self._sink.checksum,
            tar_size=self._sink.size,
        )
        self._pack_size = 0
