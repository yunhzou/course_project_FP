"""Run backup strategies and report their results to the scheduler."""

import hashlib
import shutil
import tarfile
from collections.abc import Callable, Iterable
from contextlib import ExitStack
from os import fstat
from pathlib import Path
from tempfile import TemporaryDirectory

from backup_schedule import Strategy


def _checksum(path: Path) -> str:
    with path.open("rb") as stream:
        return "sha256:" + hashlib.file_digest(stream, "sha256").hexdigest()


def _process_files(
    source: Path, paths: Iterable[str], emit: Callable[..., None], sink: Path | None = None
) -> int:
    event = "FILE_VERIFIED" if sink is None else "FILE_BACKED_UP"
    total_size = 0
    for path in paths:
        file = source / path
        if sink is not None:
            backup = sink / path
            backup.parent.mkdir(parents=True, exist_ok=True)
            file = shutil.copyfile(file, backup)
        size = file.stat().st_size
        emit(event, path=path, size=size, checksum=_checksum(file))
        total_size += size
    return total_size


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
            checksum=_checksum(pack_path), tar_size=pack_path.stat().st_size,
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
                    archive = resources.enter_context(
                        tarfile.open(pack_path, "w", format=tarfile.GNU_FORMAT)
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
    strategy: Strategy, source: Path, paths: Iterable[str], timestamp: str, emit: Callable[..., None]
) -> dict[str, int]:
    """Process selected paths and return the strategy's completion fields."""
    if strategy.kind == "verify":
        return {"total_size": _process_files(source, paths, emit)}

    # The scheduler's sink discards backups after each job.
    with TemporaryDirectory() as directory:
        sink = Path(directory)
        if strategy.kind == "full":
            return {"total_size": _process_files(source, paths, emit, sink)}
        return _pack_files(source, paths, sink, strategy.max_pack_bytes, timestamp, emit)
