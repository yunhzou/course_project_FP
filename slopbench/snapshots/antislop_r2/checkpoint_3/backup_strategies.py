"""Run backup strategies and report their results to the scheduler."""

import shutil
import tarfile
from collections.abc import Callable, Iterable, Mapping
from contextlib import ExitStack, nullcontext
from os import fstat
from pathlib import Path
from tempfile import TemporaryDirectory

from backup_destination import staged_backup
from backup_files import checksum
from backup_schedule import Strategy


def _process_files(
    source: Path,
    paths: Iterable[str],
    emit: Callable[..., None],
    *,
    event: str,
    sink: Path | None,
    dest_state: Mapping[str, str],
) -> dict[str, int]:
    total_size = skipped = 0
    for path in paths:
        file = source / path
        digest = checksum(file) if path in dest_state else None
        if digest is not None and digest == dest_state[path]:
            emit("FILE_SKIPPED_UNCHANGED", path=path, hash=digest)
            skipped += 1
            continue

        if sink is not None:
            with staged_backup(sink, path) as backup:
                shutil.copyfile(file, backup)
                size, digest = backup.stat().st_size, checksum(backup)
        else:
            size, digest = file.stat().st_size, digest or checksum(file)
        emit(event, path=path, size=size, checksum=digest)
        total_size += size
    return {
        "total_size": total_size,
        "files_skipped_unchanged": skipped,
        "dest_state_files": len(dest_state),
    }


def _pack_files(
    source: Path,
    paths: Iterable[str],
    sink: Path,
    limit: int,
    timestamp: str,
    emit: Callable[..., None],
) -> dict[str, int]:
    pack_id = pack_size = total_size = 0
    archive = None

    def finalize_pack() -> None:
        nonlocal archive, pack_size
        resources.close()
        emit(
            "PACK_CREATED", name=pack_path.name, size=pack_size, timestamp=timestamp,
            checksum=checksum(pack_path), tar_size=pack_path.stat().st_size,
        )
        archive = None
        pack_size = 0

    with ExitStack() as resources:
        for path in paths:
            with (source / path).open("rb") as stream:
                # TarInfo starts with zeroed ownership and timestamps.
                entry = tarfile.TarInfo(path)
                entry.size = fstat(stream.fileno()).st_size
                entry.mode = 0o644
                if archive is not None and pack_size + entry.size > limit:
                    finalize_pack()
                if archive is None:
                    pack_id += 1
                    pack_path = sink / f"pack-{pack_id}.tar"
                    temporary = resources.enter_context(staged_backup(sink, pack_path.name))
                    archive = resources.enter_context(
                        tarfile.open(temporary, "w", format=tarfile.GNU_FORMAT)
                    )
                archive.addfile(entry, stream)
            pack_size += entry.size
            total_size += entry.size
            emit("FILE_PACKED", path=path, size=entry.size, pack_id=pack_id)
            if pack_size > limit:
                finalize_pack()
        if archive is not None:
            finalize_pack()

    return {"packs": pack_id, "total_size": total_size}


def run_strategy(
    strategy: Strategy,
    source: Path,
    paths: Iterable[str],
    timestamp: str,
    emit: Callable[..., None],
    *,
    sink: Path | None = None,
    dest_state: Mapping[str, str] | None = None,
) -> dict[str, int]:
    """Process selected paths and return the strategy's completion fields."""
    if strategy.kind != "pack":
        verify = strategy.kind == "verify"
        return _process_files(
            source, paths, emit,
            event="FILE_VERIFIED" if verify else "FILE_BACKED_UP",
            sink=None if verify else sink,
            dest_state=dest_state or {},
        )

    with TemporaryDirectory() if sink is None else nullcontext(sink) as directory:
        return _pack_files(source, paths, Path(directory), strategy.max_pack_bytes, timestamp, emit)
