"""Read existing tar packs and publish changes to newly grouped packs."""

import re
import tarfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from backup_files import checksum, stream_checksum


@dataclass(frozen=True)
class PackMember:
    size: int
    checksum: str


@dataclass(frozen=True)
class ExistingPack:
    checksum: str
    members: dict[str, PackMember]

    @property
    def size(self) -> int:
        return sum(member.size for member in self.members.values())


def load_packs(destination: Path, emit: Callable[..., None]) -> dict[int, ExistingPack]:
    """Index regular file members without extracting them to disk."""
    paths = {}
    for path in destination.glob("pack-*.tar"):
        match = re.fullmatch(r"pack-([1-9][0-9]*)\.tar", path.name)
        if match and path.is_file():
            paths[int(match[1])] = path

    packs = {}
    for pack_id, path in sorted(paths.items()):
        members = {}
        with path.open("rb") as stream:
            archive_checksum = stream_checksum(stream)
            stream.seek(0)
            with tarfile.open(fileobj=stream, mode="r:") as archive:
                for entry in archive:
                    if not entry.isfile():
                        continue
                    member_stream = archive.extractfile(entry)
                    if member_stream is not None:
                        with member_stream:
                            members[entry.name] = PackMember(
                                entry.size, stream_checksum(member_stream)
                            )
        packs[pack_id] = ExistingPack(archive_checksum, members)
        emit("PACK_LOADED", name=path.name, files_total=len(members), checksum=archive_checksum)
    return packs


class PackWriter:
    """Group files in source order and stage only new or modified archives."""

    def __init__(
        self, source: Path, staging: Path, limit: int, timestamp: str,
        previous: dict[int, ExistingPack], emit: Callable[..., None],
    ) -> None:
        self.source = source
        self.staging = staging
        self.limit = limit
        self.timestamp = timestamp
        self.previous = previous
        self.emit = emit
        self.packs = 0
        self.files_skipped_unchanged = 0
        self.members: dict[str, int] = {}
        self.size = 0
        self.matches = 0

    def add(self, path: str) -> int:
        file = self.source / path
        size = file.stat().st_size
        previous = self.previous.get(self.packs + 1)
        starts_new_pack = bool(self.members) and self.size + size > self.limit

        # Report an unchanged pack before events for the next pack.
        if starts_new_pack and self._is_unchanged(previous):
            self.finish_pack()
            starts_new_pack = False
        self.emit("FILE_SELECTED", path=path)
        if starts_new_pack:
            self.finish_pack()

        pack_id = self.packs + 1
        previous = self.previous.get(pack_id)
        member = previous.members.get(path) if previous is not None else None
        self.members[path] = size
        self.size += size
        if member is not None and member.size == size and checksum(file) == member.checksum:
            self.matches += 1
            self.files_skipped_unchanged += 1
            self.emit(
                "PACK_SKIP_UNCHANGED", pack_id=pack_id, path=path, size=size,
                hash=member.checksum,
            )
        else:
            self.emit("FILE_PACKED", pack_id=pack_id, path=path, size=size)

        if self.size > self.limit:
            self.finish_pack()
        return size

    def _is_unchanged(self, previous: ExistingPack | None) -> bool:
        return previous is not None and self.matches == len(self.members) == len(previous.members)

    def finish_pack(self) -> None:
        """Compare the finished group with the archive at the same pack number."""
        if not self.members:
            return

        self.packs += 1
        path = self.staging / f"pack-{self.packs}.tar"
        previous = self.previous.get(self.packs)
        if previous is not None and self._is_unchanged(previous):
            self.emit("PACK_UNCHANGED", name=path.name, checksum=previous.checksum)
        else:
            self._write_pack(path, previous)
        self.members.clear()
        self.size = self.matches = 0

    def _write_pack(self, path: Path, previous: ExistingPack | None) -> None:
        with tarfile.open(path, "w", format=tarfile.GNU_FORMAT) as archive:
            for name, size in self.members.items():
                entry = tarfile.TarInfo(name)
                entry.size = size
                with (self.source / name).open("rb") as stream:
                    archive.addfile(entry, stream)

        fields = dict(
            name=path.name, size=self.size, timestamp=self.timestamp,
            checksum=checksum(path), tar_size=path.stat().st_size,
        )
        if previous is None:
            self.emit("PACK_CREATED", **fields)
        else:
            self.emit(
                "PACK_UPDATED", old_size=previous.size, old_checksum=previous.checksum, **fields
            )
