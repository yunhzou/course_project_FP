"""Resolve backup locations and publish completed backup files."""

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import IO

from backup_files import file_details, relative_files


def destination_directory(root: Path | None, uri: str, job_id: str) -> Path | None:
    """Resolve a job's backup directory within the optional backup root."""
    if not isinstance(uri, str) or not uri.startswith("backup://"):
        raise ValueError(f"Expected a backup:// destination, got {uri!r}")

    relative = Path(uri.removeprefix("backup://"))
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError(f"Destination must be within the backup root: {uri!r}")
    if not isinstance(job_id, str) or job_id in ("", ".", "..") or Path(job_id).name != job_id:
        raise ValueError(f"Job ID must be a single directory name: {job_id!r}")
    if root is None:
        return None

    base = (root / relative).resolve()
    directory = (base / job_id).resolve()
    if not base.is_relative_to(root) or base not in directory.parents:
        raise ValueError(f"Job {job_id!r} must have its own directory within {uri!r}")
    return directory


def destination_state(directory: Path | None) -> dict[str, str]:
    """Index the checksums of existing individual backups by relative path."""
    if directory is None or not directory.exists():
        return {}
    if not directory.is_dir():
        raise NotADirectoryError(directory)

    state = {}
    for name in relative_files(directory):
        path = directory / name
        if path.suffix != ".tar" and not path.is_symlink():
            _, state[name] = file_details(path)
    return state


def back_up_file(source: Path, directory: Path, name: str) -> tuple[int, str]:
    """Copy a source file to its job directory and measure the copy."""
    path = directory / name
    if not path.parent.resolve().is_relative_to(directory):
        raise ValueError(f"Backup path must be within the job directory: {name!r}")
    with backup_output(path) as output:
        return file_details(source, output)


@contextmanager
def backup_output(path: Path) -> Iterator[IO[bytes]]:
    """Publish a file atomically once its contents have been written."""
    path.parent.mkdir(parents=True, exist_ok=True)
    stream = NamedTemporaryFile(mode="wb", dir=path.parent, delete=False)
    temporary = Path(stream.name)
    try:
        with stream:
            yield stream.file
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
