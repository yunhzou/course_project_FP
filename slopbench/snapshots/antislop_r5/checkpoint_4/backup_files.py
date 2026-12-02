"""Resolve mounted sources, match exclusion globs, and hash files."""

import hashlib
import re
from fnmatch import translate
from pathlib import Path
from typing import BinaryIO


GLOB_TOKENS = re.compile(r"(?<![^/])\*{2,}/|\*+|\?|\[!?\]?[^\]]*\]|.", re.DOTALL)


def compile_glob(pattern: str) -> re.Pattern[str]:
    """Compile a case-sensitive glob with component-aware wildcards."""
    parts = []
    for token in GLOB_TOKENS.findall(pattern):
        if token == "*":
            parts.append("[^/]*")
        elif token.startswith("*"):
            parts.append("(?:[^/]+/)*" if token.endswith("/") else ".*")
        elif token == "?":
            parts.append("[^/]")
        elif token.startswith("[") and len(token) > 1:
            # Reuse fnmatch's class syntax without its end-of-string anchor.
            parts.append("(?!/)" + translate(token).removesuffix(r"\Z").removesuffix(r"\z"))
        else:
            parts.append(re.escape(token))
    return re.compile("".join(parts), re.DOTALL)


def source_files(mount: Path, source: str) -> list[str]:
    """Return file paths relative to the source, in full-path lexical order."""
    return relative_files(source_directory(mount, source))


def relative_files(directory: Path) -> list[str]:
    return sorted(
        path.relative_to(directory).as_posix()
        for path in directory.rglob("*")
        if path.is_file()
    )


def checksum(path: Path) -> str:
    """Return the SHA-256 checksum in the event format."""
    with path.open("rb") as stream:
        return stream_checksum(stream)


def stream_checksum(stream: BinaryIO) -> str:
    return f"sha256:{hashlib.file_digest(stream, 'sha256').hexdigest()}"


def source_directory(mount: Path, source: str) -> Path:
    scheme, separator, relative = source.partition("://")
    if scheme != "mount" or not separator:
        raise ValueError(f"expected a mount:// source, got {source!r}")
    directory = (mount / relative).resolve()
    if Path(relative).is_absolute() or not directory.is_relative_to(mount):
        raise ValueError(f"source {source!r} must be relative to the mount")
    if not directory.is_dir():
        raise NotADirectoryError(directory)
    return directory
