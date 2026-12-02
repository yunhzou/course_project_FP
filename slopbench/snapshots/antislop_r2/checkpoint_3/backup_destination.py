"""Resolve job destinations, read their state, and publish completed backups."""

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile

from backup_files import checksum


STAGING_SUFFIX = ".backup-part"


def destination_directory(root: Path | None, uri: str, job_id: str) -> Path | None:
    """Resolve a backup URI and job ID within the configured root."""
    if not uri.startswith("backup://"):
        raise ValueError(f"destination must start with backup://: {uri}")
    relative = Path(uri.removeprefix("backup://"))
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError(f"destination must be inside the backup root: {uri}")
    if job_id in ("", ".", "..") or Path(job_id).name != job_id:
        raise ValueError(f"job ID must be a single directory name: {job_id}")
    if root is None:
        return None

    directory = (root / relative / job_id).resolve()
    if directory == root or not directory.is_relative_to(root):
        raise ValueError(f"job directory must be inside the backup root: {directory}")
    return directory


def load_destination_state(directory: Path | None) -> dict[str, str]:
    """Index the existing file backups by their source-relative paths."""
    if directory is None:
        return {}
    return {
        path.relative_to(directory).as_posix(): checksum(path)
        for path in directory.rglob("*")
        if path.suffix not in (".tar", STAGING_SUFFIX) and path.is_file() and not path.is_symlink()
    }


@contextmanager
def staged_backup(directory: Path, relative_path: str) -> Iterator[Path]:
    """Replace the destination only after its new contents are complete."""
    destination = directory / relative_path
    if not destination.parent.resolve().is_relative_to(directory):
        raise ValueError(f"backup path must be inside the job directory: {relative_path}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=destination.parent, suffix=STAGING_SUFFIX, delete=False) as stream:
        temporary = Path(stream.name)
    try:
        yield temporary
        temporary.replace(destination)
    finally:
        temporary.unlink(missing_ok=True)
