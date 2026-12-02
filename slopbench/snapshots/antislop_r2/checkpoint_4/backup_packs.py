"""Read existing pack manifests and publish incremental tar backups."""

import re
import tarfile
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from os import fstat
from pathlib import Path

from backup_destination import staged_backup
from backup_files import checksum, stream_checksum


PACK_NAME = re.compile(r"pack-([1-9][0-9]*)\.tar")


@dataclass(frozen=True)
class ExistingPack:
    path: Path
    checksum: str
    size: int
    files_total: int
    members: dict[str, tuple[int, str]]


def _read_pack(path: Path) -> ExistingPack:
    members = {}
    size = files_total = 0
    with path.open("rb") as stream:
        with tarfile.open(fileobj=stream, mode="r:") as archive:
            for entry in archive:
                if entry.isfile() and (member := archive.extractfile(entry)) is not None:
                    with member:
                        members[entry.name] = (entry.size, stream_checksum(member))
                    size += entry.size
                    files_total += 1
        stream.seek(0)
        return ExistingPack(path, stream_checksum(stream), size, files_total, members)


def _load_packs(sink: Path, emit: Callable[..., None]) -> dict[int, ExistingPack]:
    paths = {}
    for path in sink.glob("pack-*.tar"):
        match = PACK_NAME.fullmatch(path.name)
        if match and path.is_file() and not path.is_symlink():
            paths[int(match[1])] = path

    packs = {}
    for pack_id, path in sorted(paths.items()):
        pack = _read_pack(path)
        packs[pack_id] = pack
        emit("PACK_LOADED", name=path.name, files_total=pack.files_total, checksum=pack.checksum)
    return packs


def _write_pack(source: Path, path: Path, members: Mapping[str, int]) -> None:
    with staged_backup(path.parent, path.name) as temporary:
        with tarfile.open(temporary, "w", format=tarfile.GNU_FORMAT) as archive:
            for name, size in members.items():
                # TarInfo starts with zeroed ownership and timestamps.
                entry = tarfile.TarInfo(name)
                entry.size = size
                entry.mode = 0o644
                with (source / name).open("rb") as stream:
                    if fstat(stream.fileno()).st_size != size:
                        raise ValueError(f"source file changed size while packing: {name}")
                    archive.addfile(entry, stream)


def pack_files(
    source: Path,
    paths: Iterable[str],
    sink: Path,
    limit: int,
    timestamp: str,
    emit: Callable[..., None],
) -> dict[str, int]:
    """Repack selected paths in order, reusing archives with identical members."""
    existing = _load_packs(sink, emit)
    pack_id = 1
    pack_size = pack_skipped = total_size = skipped = 0
    members: dict[str, int] = {}

    def finalize_pack() -> None:
        nonlocal pack_id, pack_size, pack_skipped
        name = f"pack-{pack_id}.tar"
        old = existing.get(pack_id)
        if old is not None and len(members) == pack_skipped == old.files_total:
            emit("PACK_UNCHANGED", name=name, checksum=old.checksum)
        else:
            path = sink / name
            _write_pack(source, path, members)
            fields = {
                "name": name, "size": pack_size, "timestamp": timestamp,
                "checksum": checksum(path), "tar_size": path.stat().st_size,
            }
            if old is None:
                emit("PACK_CREATED", **fields)
            else:
                emit("PACK_UPDATED", **fields, old_size=old.size, old_checksum=old.checksum)
        members.clear()
        pack_id += 1
        pack_size = pack_skipped = 0

    for path in paths:
        file = source / path
        size = file.stat().st_size
        if members and pack_size + size > limit:
            finalize_pack()

        members[path] = size
        pack_size += size
        total_size += size
        old = existing.get(pack_id)
        previous = old.members.get(path) if old is not None else None
        if (
            previous is not None
            and previous[0] == size
            and (digest := checksum(file)) == previous[1]
        ):
            emit("PACK_SKIP_UNCHANGED", pack_id=pack_id, path=path, size=size, hash=digest)
            pack_skipped += 1
            skipped += 1
        else:
            emit("FILE_PACKED", pack_id=pack_id, path=path, size=size)
        if pack_size > limit:
            finalize_pack()
    if members:
        finalize_pack()

    # The current layout can use fewer archives after files shrink or disappear.
    for number, pack in existing.items():
        if number >= pack_id:
            pack.path.unlink()

    totals = {"packs": pack_id - 1, "total_size": total_size}
    if existing:
        totals.update(files_skipped_unchanged=skipped, dest_state_files=0)
    return totals
