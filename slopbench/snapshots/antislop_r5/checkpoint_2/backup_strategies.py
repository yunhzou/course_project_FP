"""Copy, verify, and archive selected files."""

import hashlib
import shutil
import tarfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory


@contextmanager
def backup_directory(destination: str | None) -> Iterator[Path]:
    """Stage backup files and publish them to a local destination on success."""
    output = Path(destination) if destination and "://" not in destination else None
    if output is not None:
        output.mkdir(parents=True, exist_ok=True)

    with TemporaryDirectory(dir=output) as temporary:
        staging = Path(temporary)
        yield staging
        if output is not None:
            for file in staging.rglob("*"):
                if file.is_file():
                    target = output / file.relative_to(staging)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    file.replace(target)


def checksum(path: Path) -> str:
    with path.open("rb") as stream:
        return f"sha256:{hashlib.file_digest(stream, 'sha256').hexdigest()}"


def process_file(
    source: Path, path: str, destination: Path | None, emit: Callable[..., None]
) -> int:
    file = source / path
    event = "FILE_VERIFIED"
    if destination is not None:
        copy = destination / path
        copy.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(file, copy)
        file = copy
        event = "FILE_BACKED_UP"

    size = file.stat().st_size
    emit(event, path=path, size=size, checksum=checksum(file))
    return size


class PackWriter:
    """Write one GNU tar at a time, splitting by uncompressed content size."""

    def __init__(
        self, destination: Path, limit: int, timestamp: str, emit: Callable[..., None]
    ) -> None:
        self.destination = destination
        self.limit = limit
        self.timestamp = timestamp
        self.emit = emit
        self.packs = 0
        self.size = 0
        self.archive: tarfile.TarFile | None = None

    def add(self, source: Path, path: str) -> int:
        file = source / path
        size = file.stat().st_size
        if self.archive is not None and self.size + size > self.limit:
            self.finish_pack()

        pack_id = self.packs + 1
        if self.archive is None:
            self.archive = tarfile.open(
                self.destination / f"pack-{pack_id}.tar", "w", format=tarfile.GNU_FORMAT
            )

        entry = tarfile.TarInfo(path)
        entry.size = size
        entry.mtime = 0
        entry.mode = 0o644
        entry.uid = entry.gid = 0
        entry.uname = entry.gname = ""
        with file.open("rb") as stream:
            self.archive.addfile(entry, stream)
        self.size += size
        self.emit("FILE_PACKED", path=path, size=size, pack_id=pack_id)
        if self.size > self.limit:
            self.finish_pack()
        return size

    def finish_pack(self) -> None:
        """Finalize a pending pack and report the checksum of the written archive."""
        if self.archive is None:
            return

        self.archive.close()
        self.archive = None
        self.packs += 1
        path = self.destination / f"pack-{self.packs}.tar"
        self.emit(
            "PACK_CREATED", name=path.name, size=self.size, timestamp=self.timestamp,
            checksum=checksum(path), tar_size=path.stat().st_size,
        )
        self.size = 0

    def close(self) -> None:
        if self.archive is not None:
            self.archive.close()
