"""Copy and verify selected files."""

import shutil
from collections.abc import Callable
from pathlib import Path

from backup_files import checksum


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
