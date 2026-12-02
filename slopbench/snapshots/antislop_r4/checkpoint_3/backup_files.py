"""Resolve mounted sources and classify files for a backup job."""

from collections.abc import Iterator
from pathlib import Path

from wcmatch import glob


def source_directory(mount: Path, source: str) -> Path:
    """Resolve a mount:// source to a directory within the mount."""
    if not source.startswith("mount://"):
        raise ValueError(f"expected a mount:// source, got {source!r}")
    directory = (mount / source.removeprefix("mount://").lstrip("/")).resolve()
    if not directory.is_relative_to(mount) or not directory.is_dir():
        raise ValueError(f"source is not a directory within the mount: {source}")
    return directory


def classify_files(
    directory: Path, patterns: tuple[str, ...], backup_tree: Path | None = None
) -> Iterator[tuple[str, str | None]]:
    """Yield sorted relative POSIX paths with their first exclusion, if any."""
    flags = glob.GLOBSTAR | glob.FORCEUNIX | glob.CASE | glob.DOTMATCH
    rules = [(pattern, glob.compile(pattern, flags=flags)) for pattern in patterns]
    paths = sorted(
        path.relative_to(directory).as_posix()
        for path in directory.rglob("*")
        if (backup_tree is None or not path.is_relative_to(backup_tree)) and path.is_file()
    )
    for path in paths:
        yield path, next((pattern for pattern, rule in rules if rule.match(path)), None)
