"""Copy, verify, or pack selected backup files."""

import hashlib
import os
import shutil
import tarfile
from collections.abc import Callable
from contextlib import ExitStack, nullcontext
from pathlib import Path
from typing import BinaryIO

from backup_files import backup_output, file_checksum


class ChecksumSink:
    """Measure and hash output while optionally writing it to a file."""

    def __init__(self, output: BinaryIO | None) -> None:
        self._digest = hashlib.sha256()
        self._output = output
        self.size = 0

    def write(self, data: bytes) -> int:
        if self._output is not None:
            self._output.write(data)
        self._digest.update(data)
        size = len(data)
        self.size += size
        return size

    @property
    def checksum(self) -> str:
        return f"sha256:{self._digest.hexdigest()}"


class IndividualBackup:
    """Copy or verify files individually and measure the selected content."""

    def __init__(
        self,
        root: Path,
        kind: str,
        destination: Path | None,
        state: dict[str, str],
        emit: Callable[..., None],
    ) -> None:
        self.root = root
        self.kind = kind
        self.destination = destination
        self.state = state
        self.emit = emit
        self.total_size = 0
        self.skipped = 0

    def process(self, path: str) -> None:
        with (self.root / path).open("rb") as source:
            previous = self.state.get(path)
            checksum = (
                file_checksum(source) if previous is not None or self.kind == "verify" else None
            )
            if previous is not None and checksum == previous:
                self.skipped += 1
                self.emit("FILE_SKIPPED_UNCHANGED", path=path, hash=checksum)
                return

            if self.kind == "full":
                if previous is not None:
                    source.seek(0)
                output = (
                    backup_output(self.destination, path)
                    if self.destination is not None
                    else nullcontext()
                )
                with output as stream:
                    sink = ChecksumSink(stream)
                    shutil.copyfileobj(source, sink)
                size, checksum = sink.size, sink.checksum
                event = "FILE_BACKED_UP"
            else:
                size = os.fstat(source.fileno()).st_size
                event = "FILE_VERIFIED"

        self.total_size += size
        self.emit(event, path=path, size=size, checksum=checksum)

    def finish(self) -> dict[str, int]:
        return {
            "total_size": self.total_size,
            "files_skipped_unchanged": self.skipped,
            "dest_state_files": len(self.state),
        }


class PackBackup:
    """Write sequential GNU tar archives limited by their unpadded content size."""

    def __init__(
        self,
        root: Path,
        limit: int,
        timestamp: str,
        destination: Path | None,
        outputs: ExitStack,
        emit: Callable[..., None],
    ) -> None:
        self.root = root
        self.limit = limit
        self.timestamp = timestamp
        self.destination = destination
        self._outputs = outputs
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
                output = (
                    self._outputs.enter_context(
                        backup_output(self.destination, f"pack-{self.packs + 1}.tar")
                    )
                    if self.destination is not None
                    else None
                )
                self._sink = ChecksumSink(output)
                self._archive = self._outputs.enter_context(
                    tarfile.open(mode="w|", fileobj=self._sink, format=tarfile.GNU_FORMAT)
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
        self._outputs.close()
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
