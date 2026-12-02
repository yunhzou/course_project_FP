"""Copy, verify, or pack selected backup files."""

import hashlib
import os
import re
import shutil
import tarfile
from collections.abc import Callable
from contextlib import ExitStack, nullcontext
from dataclasses import dataclass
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


@dataclass(frozen=True)
class PackState:
    checksum: str
    size: int
    files_total: int
    files: dict[str, tuple[int, str]]


def load_packs(destination: Path | None, emit: Callable[..., None]) -> dict[int, PackState]:
    """Index existing packs by number and hash their regular members in place."""
    if destination is None:
        return {}

    paths = {}
    for path in destination.glob("pack-*.tar"):
        match = re.fullmatch(r"pack-([1-9][0-9]*)\.tar", path.name)
        if match and not path.is_symlink() and path.is_file():
            paths[int(match[1])] = path

    packs = {}
    for pack_id, path in sorted(paths.items()):
        files = {}
        size = files_total = 0
        with path.open("rb") as stream:
            checksum = file_checksum(stream)
            stream.seek(0)
            with tarfile.open(fileobj=stream, mode="r:") as archive:
                for entry in archive:
                    if not entry.isfile():
                        continue
                    member = archive.extractfile(entry)
                    if member is None:
                        continue
                    with member:
                        files[entry.name] = entry.size, file_checksum(member)
                    files_total += 1
                    size += entry.size
        packs[pack_id] = PackState(checksum, size, files_total, files)
        emit("PACK_LOADED", name=path.name, files_total=files_total, checksum=checksum)
    return packs


class ChecksummedReader:
    """Hash the bytes tarfile reads from a source member."""

    def __init__(self, source: BinaryIO) -> None:
        self.source = source
        self.digest = hashlib.sha256()

    def read(self, size: int) -> bytes:
        data = self.source.read(size)
        self.digest.update(data)
        return data

    @property
    def checksum(self) -> str:
        return f"sha256:{self.digest.hexdigest()}"


class PackBackup:
    """Build sequential tar packs and compare them with their destination counterparts."""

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
        self._pack_files = 0
        self._pack_skipped = 0
        self._skipped = 0
        self._sink: ChecksumSink
        self._archive: tarfile.TarFile | None = None
        self._previous = load_packs(destination, emit)

    def process(self, path: str) -> None:
        with (self.root / path).open("rb") as source:
            size = os.fstat(source.fileno()).st_size
            starts_next = self._archive is not None and self._pack_size + size > self.limit
            # An unchanged pack can be reported before selecting the next file.
            if starts_next and self._is_unchanged():
                self._finalize_pack()
            self.emit("FILE_SELECTED", path=path)
            if starts_next and self._archive is not None:
                self._finalize_pack()

            pack_id = self.packs + 1
            if self._archive is None:
                output = (
                    self._outputs.enter_context(
                        backup_output(
                            self.destination,
                            f"pack-{pack_id}.tar",
                            publish=lambda: not self._is_unchanged(),
                        )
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
            previous = self._previous.get(pack_id)
            old_member = previous.files.get(path) if previous is not None else None
            reader = ChecksummedReader(source) if old_member is not None else None
            self._archive.addfile(entry, reader if reader is not None else source)

        self._pack_size += size
        self._pack_files += 1
        self.total_size += size
        if reader is not None and old_member == (size, reader.checksum):
            self._pack_skipped += 1
            self._skipped += 1
            self.emit(
                "PACK_SKIP_UNCHANGED", path=path, size=size, pack_id=pack_id, hash=reader.checksum
            )
        else:
            self.emit("FILE_PACKED", path=path, size=size, pack_id=pack_id)
        if size > self.limit:
            self._finalize_pack()

    def finish(self) -> dict[str, int]:
        self._finalize_pack()
        totals = {"packs": self.packs, "total_size": self.total_size}
        if self._previous:
            totals.update(files_skipped_unchanged=self._skipped, dest_state_files=0)
        return totals

    def _is_unchanged(self) -> bool:
        previous = self._previous.get(self.packs + 1)
        return previous is not None and self._pack_skipped == self._pack_files == previous.files_total

    def _finalize_pack(self) -> None:
        if self._archive is None:
            return
        previous = self._previous.get(self.packs + 1)
        unchanged = self._is_unchanged()
        self._outputs.close()
        self._archive = None
        self.packs += 1
        name = f"pack-{self.packs}.tar"
        if previous is not None and unchanged:
            self.emit("PACK_UNCHANGED", name=name, checksum=previous.checksum)
        else:
            fields = (
                {"old_size": previous.size, "old_checksum": previous.checksum}
                if previous is not None
                else {}
            )
            self.emit(
                "PACK_CREATED" if previous is None else "PACK_UPDATED",
                name=name,
                size=self._pack_size,
                timestamp=self.timestamp,
                checksum=self._sink.checksum,
                tar_size=self._sink.size,
                **fields,
            )
        self._pack_size = 0
        self._pack_files = 0
        self._pack_skipped = 0
