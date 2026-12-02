"""Resolve job destinations and read the checksums from previous backups."""

from pathlib import Path

from backup_strategies import verify_file


def job_destination(root: Path, destination: str, job_id: str) -> Path:
    if Path(job_id).name != job_id or job_id in ("", ".", ".."):
        raise ValueError(f"invalid job ID for a backup directory: {job_id!r}")
    directory = (root / destination.removeprefix("backup://").lstrip("/")).resolve()
    job_directory = (directory / job_id).resolve()
    if not directory.is_relative_to(root) or job_directory != directory / job_id:
        raise ValueError(f"backup destination must stay within {root}: {destination!r}")
    return job_directory


def load_destination_state(directory: Path) -> dict[str, str]:
    """Index regular backup files by source-relative path, omitting tar archives."""
    return {
        path.relative_to(directory).as_posix(): verify_file(path)[1]
        for path in directory.rglob("*")
        if path.suffix != ".tar" and not path.is_symlink() and path.is_file()
    }


def destination_file(directory: Path, path: str) -> Path:
    target = directory / path
    if not target.parent.resolve().is_relative_to(directory):
        raise ValueError(f"backup path must stay within {directory}: {path!r}")
    return target
