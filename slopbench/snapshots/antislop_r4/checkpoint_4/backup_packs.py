"""Read existing packs and rebuild them from sorted source files."""

import re
import tarfile
from collections.abc import Iterator
from dataclasses import dataclass
from os import fstat
from pathlib import Path

from backup_strategies import content_checksum, open_backup_sink


PACK_NAME = re.compile(r"pack-([1-9][0-9]*)\.tar")
PackEvent = tuple[str, dict[str, str | int]]


def pack_name(pack_id: int) -> str:
    return f"pack-{pack_id}.tar"


@dataclass(frozen=True)
class ExistingPack:
    checksum: str
    size: int
    files_total: int
    members: dict[str, tuple[int, str]]


def read_pack(path: Path) -> ExistingPack:
    """Hash the archive and index its regular files without extracting them."""
    members: dict[str, tuple[int, str]] = {}
    size = files_total = 0
    with path.open("rb") as source:
        checksum = content_checksum(source)
        source.seek(0)
        with tarfile.open(fileobj=source, mode="r:") as archive:
            for entry in archive:
                if not entry.isfile():
                    continue
                member = archive.extractfile(entry)
                assert member is not None
                with member:
                    members[entry.name] = (entry.size, content_checksum(member))
                size += entry.size
                files_total += 1
    return ExistingPack(checksum, size, files_total, members)


def load_packs(directory: Path | None) -> dict[int, ExistingPack]:
    """Load numbered packs in numeric order from the job directory."""
    if directory is None or not directory.exists():
        return {}
    paths = {}
    for path in directory.iterdir():
        match = PACK_NAME.fullmatch(path.name)
        if match and not path.is_symlink() and path.is_file():
            paths[int(match[1])] = path
    return {pack_id: read_pack(paths[pack_id]) for pack_id in sorted(paths)}


def write_pack(
    directory: Path, name: str, destination: Path | None, members: list[tuple[str, int]]
) -> tuple[int, str]:
    """Write a deterministic GNU tar and return its on-disk size and checksum."""
    target = destination / name if destination is not None else None
    with open_backup_sink(target) as sink:
        with tarfile.open(name=name, fileobj=sink, mode="w", format=tarfile.GNU_FORMAT) as archive:
            for path, size in members:
                entry = tarfile.TarInfo(path)
                entry.size = size
                with (directory / path).open("rb") as source:
                    archive.addfile(entry, source)
    return sink.size, f"sha256:{sink.digest.hexdigest()}"


class PackWriter:
    """Group files by content size and publish only new or changed packs."""

    def __init__(
        self,
        directory: Path,
        limit: int,
        timestamp: str,
        destination: Path | None,
        existing: dict[int, ExistingPack],
    ) -> None:
        self.directory = directory
        self.limit = limit
        self.timestamp = timestamp
        self.destination = destination
        self.existing = existing
        self.count = 0
        self.total_size = 0
        self.skipped = 0
        self._members: list[tuple[str, int]] = []
        self._size = 0
        self._matched = 0

    def _matches(self, previous: ExistingPack | None) -> bool:
        return previous is not None and previous.files_total == self._matched == len(self._members)

    def add(self, path: str) -> Iterator[PackEvent]:
        """Select a file and close the current pack if the file will not fit."""
        with (self.directory / path).open("rb") as source:
            size = fstat(source.fileno()).st_size
            rollover = bool(self._members) and self._size + size > self.limit
            # Unchanged packs report completion before selecting the next pack's first file.
            finish_unchanged = rollover and self._matches(self.existing.get(self.count + 1))
            if finish_unchanged:
                yield from self.finish()
            yield "FILE_SELECTED", {"path": path}
            if rollover and not finish_unchanged:
                yield from self.finish()

            pack_id = self.count + 1
            previous = self.existing.get(pack_id)
            original = previous.members.get(path) if previous is not None else None
            self._members.append((path, size))
            self._size += size
            self.total_size += size
            fields = {"path": path, "size": size, "pack_id": pack_id}
            if (
                original is not None
                and size == original[0]
                and content_checksum(source) == original[1]
            ):
                self._matched += 1
                self.skipped += 1
                yield "PACK_SKIP_UNCHANGED", {**fields, "hash": original[1]}
            else:
                yield "FILE_PACKED", fields

        if size > self.limit:
            yield from self.finish()

    def finish(self) -> Iterator[PackEvent]:
        """Finish the current group, preserving an archive with identical files."""
        if not self._members:
            return

        pack_id = self.count + 1
        name = pack_name(pack_id)
        previous = self.existing.get(pack_id)
        fields: dict[str, str | int]
        if previous is not None and self._matches(previous):
            event = "PACK_UNCHANGED"
            fields = {"name": name, "checksum": previous.checksum}
        else:
            tar_size, checksum = write_pack(self.directory, name, self.destination, self._members)
            event = "PACK_CREATED"
            fields = {
                "name": name,
                "size": self._size,
                "checksum": checksum,
                "timestamp": self.timestamp,
                "tar_size": tar_size,
            }
            if previous is not None:
                event = "PACK_UPDATED"
                fields.update(old_size=previous.size, old_checksum=previous.checksum)

        self.count = pack_id
        self._members.clear()
        self._size = self._matched = 0
        yield event, fields
