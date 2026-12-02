"""Walk mounted sources and compile exclusion globs for POSIX paths."""

import fnmatch
import hashlib
import os
import re
from collections.abc import Collection
from pathlib import Path
from typing import IO


_GLOB_TOKEN = re.compile(r"(?<![^/])\*{2,}/|\*+|\?|\[!?\]?[^\]]*\]|.", re.DOTALL)
_GLOB_REGEX = {"*": "[^/]*", "?": "[^/]"}


class ChecksumSink:
    """Measure and optionally save a byte stream."""

    def __init__(self, output: IO[bytes] | None = None) -> None:
        self.size = 0
        self._digest = hashlib.sha256()
        self._output = output

    @property
    def checksum(self) -> str:
        return f"sha256:{self._digest.hexdigest()}"

    def write(self, data: bytes) -> int:
        if self._output is not None:
            self._output.write(data)
        self._digest.update(data)
        self.size += len(data)
        return len(data)


def file_details(path: Path, output: IO[bytes] | None = None) -> tuple[int, str]:
    """Return a file's byte count and checksum, optionally copying its contents."""
    sink = ChecksumSink(output)
    with path.open("rb") as stream:
        while chunk := stream.read(128 * 1024):
            sink.write(chunk)
    return sink.size, sink.checksum


def compile_glob(pattern: str) -> re.Pattern[str]:
    """Compile a case-sensitive glob for matching a complete relative path."""
    parts = []
    for token in _GLOB_TOKEN.findall(pattern):
        if token in _GLOB_REGEX:
            parts.append(_GLOB_REGEX[token])
        elif token.startswith("**"):
            parts.append("(?:.*/)?" if token.endswith("/") else ".*")
        elif token.startswith("[") and len(token) > 1:
            # Reuse fnmatch's character class syntax, with a separator guard.
            character_class = fnmatch.translate(token)
            character_class = character_class.removesuffix(r"\Z").removesuffix(r"\z")
            parts.append("(?!/)" + character_class)
        else:
            parts.append(re.escape(token))
    return re.compile("".join(parts), re.DOTALL)


def source_directory(mount: Path, source: str) -> Path:
    """Resolve a source URI within the mount."""
    if not source.startswith("mount://"):
        raise ValueError(f"Expected a mount:// source, got {source!r}")

    relative = Path(source.removeprefix("mount://"))
    directory = (mount / relative).resolve()
    if relative.is_absolute() or not directory.is_relative_to(mount):
        raise ValueError(f"Source must be within the mount root: {source!r}")
    if not directory.is_dir():
        raise NotADirectoryError(directory)
    return directory


def relative_files(directory: Path, *, omit: Collection[Path] = ()) -> list[str]:
    """Return file paths relative to the source, sorted as POSIX strings."""
    files = []
    for dirname, subdirectories, names in os.walk(directory):
        parent = Path(dirname)
        subdirectories[:] = [name for name in subdirectories if parent / name not in omit]
        files.extend(
            (parent / name).relative_to(directory).as_posix()
            for name in names
            if (parent / name).is_file()
        )
    return sorted(files)


def source_files(mount: Path, source: str) -> list[str]:
    """List the sorted relative paths for a mounted source URI."""
    return relative_files(source_directory(mount, source))
