"""Read existing packs and write deterministic tar archives."""

import hashlib
import re
import tarfile
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path

from backup_destination import backup_output
from backup_files import ChecksumSink, file_details


_PACK_NAME = re.compile(r"pack-([1-9][0-9]*)\.tar")


@dataclass(frozen=True)
class ExistingPack:
    """Checksums and payload sizes read from a destination archive."""

    checksum: str
    size: int
    files: dict[str, tuple[int, str]]


def load_packs(destination: Path | None, emit: Callable[..., None]) -> dict[int, ExistingPack]:
    """Index regular tar members by path without extracting them to disk."""
    if destination is None or not destination.exists():
        return {}

    paths = {}
    for path in destination.iterdir():
        match = _PACK_NAME.fullmatch(path.name)
        if match and not path.is_symlink() and path.is_file():
            paths[int(match[1])] = path

    packs = {}
    for pack_id, path in sorted(paths.items()):
        files = {}
        size = 0
        with path.open("rb") as stream:
            checksum = f"sha256:{hashlib.file_digest(stream, 'sha256').hexdigest()}"
            stream.seek(0)
            with tarfile.open(fileobj=stream, mode="r:") as archive:
                for member in archive:
                    if member.isfile() and (contents := archive.extractfile(member)) is not None:
                        with contents:
                            digest = hashlib.file_digest(contents, "sha256").hexdigest()
                        files[member.name] = (member.size, f"sha256:{digest}")
                        size += member.size
        packs[pack_id] = ExistingPack(checksum, size, files)
        emit("PACK_LOADED", name=path.name, files_total=len(files), checksum=checksum)
    return packs


class PackWriter:
    """Group current files by size and write only new or changed packs."""

    def __init__(
        self, limit: int, timestamp: str, emit: Callable[..., None], destination: Path | None = None
    ) -> None:
        self._limit = limit
        self._timestamp = timestamp
        self._emit = emit
        self._destination = destination
        self.loaded_packs = load_packs(destination, emit)
        self._members: list[tuple[Path, tarfile.TarInfo]] = []
        self._content_size = 0
        self._matched = 0
        self.packs = 0
        self.total_size = 0
        self.files_skipped = 0

    def _matches(self, previous: ExistingPack | None) -> bool:
        return previous is not None and self._matched == len(self._members) == len(previous.files)

    def add(self, path: Path, name: str) -> None:
        """Select a file and place it in the next pack determined by the byte limit."""
        size = path.stat().st_size
        closes_pack = bool(self._members) and self._content_size + size > self._limit
        if closes_pack and self._matches(self.loaded_packs.get(self.packs + 1)):
            # Report an unchanged pack before selecting the first file in the next pack.
            self.finish()
            closes_pack = False

        self._emit("FILE_SELECTED", path=name)
        if closes_pack:
            self.finish()

        pack_id = self.packs + 1
        previous = self.loaded_packs.get(pack_id)
        old_file = previous.files.get(name) if previous is not None else None
        if old_file is not None and old_file[0] == size and file_details(path) == old_file:
            self._matched += 1
            self.files_skipped += 1
            self._emit("PACK_SKIP_UNCHANGED", pack_id=pack_id, path=name, size=size, hash=old_file[1])
        else:
            self._emit("FILE_PACKED", pack_id=pack_id, path=name, size=size)

        entry = tarfile.TarInfo(name)
        entry.mode = 0o644
        entry.size = size
        self._members.append((path, entry))
        self._content_size += size
        self.total_size += size
        if size > self._limit:
            self.finish()

    def finish(self) -> None:
        """Report a completed pack, publishing it only if its contents changed."""
        if not self._members:
            return

        self.packs += 1
        name = f"pack-{self.packs}.tar"
        previous = self.loaded_packs.get(self.packs)
        if previous is not None and self._matches(previous):
            self._emit("PACK_UNCHANGED", name=name, checksum=previous.checksum)
        else:
            self._write(name, previous)

        self._members.clear()
        self._content_size = self._matched = 0

    def _write(self, name: str, previous: ExistingPack | None) -> None:
        output_context = (
            backup_output(self._destination / name) if self._destination is not None else nullcontext()
        )
        with output_context as output:
            sink = ChecksumSink(output)
            with tarfile.open(fileobj=sink, mode="w|", format=tarfile.GNU_FORMAT) as archive:
                for path, entry in self._members:
                    with path.open("rb") as stream:
                        archive.addfile(entry, stream)

        event = "PACK_CREATED"
        previous_details = {}
        if previous is not None:
            event = "PACK_UPDATED"
            previous_details = {"old_size": previous.size, "old_checksum": previous.checksum}
        self._emit(
            event,
            name=name,
            size=self._content_size,
            timestamp=self._timestamp,
            checksum=sink.checksum,
            tar_size=sink.size,
            **previous_details,
        )
