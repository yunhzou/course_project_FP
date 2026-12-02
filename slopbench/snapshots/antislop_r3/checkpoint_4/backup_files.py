"""Resolve backup paths, select source files, and manage destination files."""

import hashlib
import os
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from fnmatch import translate
from pathlib import Path
from tempfile import mkstemp
from typing import BinaryIO


GLOB_TOKEN = re.compile(r"(?<![^/])\*\*/|\*\*|\*|\?|\[!?\]?[^\]]*\]|.", re.DOTALL)
WILDCARDS = {"**/": "(?:.*/)?", "**": ".*", "*": "[^/]*", "?": "[^/]"}


def compile_glob(pattern: str) -> re.Pattern[str]:
    """Compile a full-path glob, allowing only double stars to cross slashes."""
    parts = []
    for match in GLOB_TOKEN.finditer(pattern):
        token = match.group()
        if token in WILDCARDS:
            parts.append(WILDCARDS[token])
        elif token.startswith("[") and len(token) > 1:
            # fnmatch handles ranges, negation, and literal brackets in a class.
            parts.append(r"(?!/)" + translate(token).removesuffix(r"\Z").removesuffix(r"\z"))
        else:
            parts.append(re.escape(token))
    return re.compile("".join(parts), re.DOTALL)


def source_directory(mount: Path, source: str) -> Path:
    """Resolve a mount URI to its directory within the mount."""
    prefix, separator, relative = source.partition("://")
    if prefix != "mount" or not separator or relative.startswith("/"):
        raise ValueError(f"Expected a mount-relative source, got {source!r}")

    mount = mount.resolve()
    directory = (mount / relative).resolve()
    if not directory.is_relative_to(mount):
        raise ValueError(f"Source is outside the mount: {source!r}")
    return directory


def source_files(mount: Path, source: str) -> list[str]:
    """Return file paths sorted lexicographically relative to the source directory."""
    directory = source_directory(mount, source)
    return sorted(
        path.relative_to(directory).as_posix()
        for path in directory.rglob("*")
        if path.is_file()
    )


def destination_directory(backup: Path | None, destination: str, job_id: str) -> Path | None:
    """Resolve a backup URI and job ID under the optional backup root."""
    prefix, separator, relative = destination.partition("://")
    relative_path = Path(relative)
    if prefix != "backup" or not separator or relative_path.is_absolute():
        raise ValueError(f"Expected a backup-relative destination, got {destination!r}")
    if job_id in {"", ".", ".."} or Path(job_id).name != job_id:
        raise ValueError(f"Expected a single directory name for job ID, got {job_id!r}")
    if backup is None:
        return None

    root = backup.resolve()
    directory = (root / relative_path).resolve()
    job_directory = directory / job_id
    if not job_directory.resolve().is_relative_to(directory) or not directory.is_relative_to(root):
        raise ValueError(f"Destination is outside the backup directory: {destination!r}")
    return job_directory


def file_checksum(stream: BinaryIO) -> str:
    return f"sha256:{hashlib.file_digest(stream, 'sha256').hexdigest()}"


def destination_state(directory: Path | None) -> dict[str, str]:
    """Index existing individual backups by source-relative path and checksum."""
    state = {}
    if directory is not None:
        for path in directory.rglob("*"):
            if path.suffix == ".tar" or path.is_symlink() or not path.is_file():
                continue
            with path.open("rb") as stream:
                state[path.relative_to(directory).as_posix()] = file_checksum(stream)
    return state


@contextmanager
def backup_output(
    directory: Path, path: str, *, publish: Callable[[], bool] | None = None
) -> Iterator[BinaryIO]:
    """Stage backup output and publish it on success if requested."""
    target = directory / path
    if not target.parent.resolve().is_relative_to(directory.resolve()):
        raise ValueError(f"Backup path is outside the job directory: {path!r}")
    target.parent.mkdir(parents=True, exist_ok=True)
    descriptor, name = mkstemp(dir=target.parent)
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            yield stream
        if publish is None or publish():
            temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)
