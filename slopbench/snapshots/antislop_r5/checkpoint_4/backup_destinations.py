"""Resolve job destinations, read existing backups, and publish staged files."""

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from backup_files import checksum, relative_files


def job_destination(backup: Path | None, destination: str, job_id: str) -> Path | None:
    """Resolve a backup URI under the CLI root or use a local destination path."""
    if not job_id or Path(job_id).name != job_id or job_id == "..":
        raise ValueError(f"job id {job_id!r} must be a single directory name")

    if destination.startswith("backup://"):
        relative = Path(destination.removeprefix("backup://"))
        if relative.is_absolute() or ".." in relative.parts:
            raise ValueError(f"destination {destination!r} must be relative to --backup")
        if backup is None:
            return None
        output = (backup / relative / job_id).resolve()
        if output == backup or not output.is_relative_to(backup):
            raise ValueError(f"destination {destination!r} must stay under --backup")
        return output

    if "://" in destination or not destination:
        raise ValueError(f"expected a backup:// URI or local path, got {destination!r}")
    return Path(destination).resolve() / job_id


def load_destination_state(destination: Path) -> dict[str, str]:
    """Index loose backup files by their source-relative paths."""
    return {
        path: checksum(destination / path)
        for path in relative_files(destination)
        if not path.endswith(".tar")
    }


@contextmanager
def backup_directory(output: Path | None) -> Iterator[Path]:
    """Stage backup files and publish them to the job directory on success."""
    if output is not None:
        output.mkdir(parents=True, exist_ok=True)

    # Keep in-progress files outside the job directory so state scans see published files.
    with TemporaryDirectory(dir=output.parent if output is not None else None) as temporary:
        staging = Path(temporary)
        yield staging
        if output is not None:
            for path in relative_files(staging):
                target = output / path
                target.parent.mkdir(parents=True, exist_ok=True)
                (staging / path).replace(target)
