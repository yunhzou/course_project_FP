"""Find source files and apply exclusion globs to their relative paths."""

import hashlib
import re
from collections.abc import Iterator
from fnmatch import translate
from pathlib import Path
from typing import BinaryIO


GLOB_TOKENS = re.compile(r"\[(?:!)?\]?[^/\]]*\]|(?<![^/])\*\*/|\*\*|\*|\?|.", re.DOTALL)
WILDCARDS = {"**/": "(?:.*/)?", "**": ".*", "*": "[^/]*", "?": "[^/]"}


def _compile_glob(pattern: str) -> re.Pattern[str]:
    parts = []
    for token in GLOB_TOKENS.findall(pattern):
        if token in WILDCARDS:
            parts.append(WILDCARDS[token])
        elif token.startswith("[") and len(token) > 1:
            # fnmatch translates the class inside a group followed by an end anchor.
            translated = translate(token)
            parts.append("(?!/)" + translated[:translated.rindex(")") + 1])
        else:
            parts.append(re.escape(token))
    return re.compile("".join(parts), re.DOTALL)


def source_directory(mount: Path, source: str) -> Path:
    """Resolve a mount URI to a directory within the mount."""
    if not source.startswith("mount://"):
        raise ValueError(f"source must start with mount://: {source}")

    root = mount.resolve()
    directory = (root / source.removeprefix("mount://")).resolve()
    if not directory.is_relative_to(root):
        raise ValueError(f"source must be inside the mount: {source}")
    return directory


def classify_files(
    mount: Path, source: str, exclusions: tuple[str, ...], *, ignored_directory: Path | None = None
) -> Iterator[tuple[str, str | None]]:
    """Yield sorted relative paths paired with their first matching rule, if any."""
    directory = source_directory(mount, source)
    rules = [(pattern, _compile_glob(pattern)) for pattern in exclusions]
    paths = sorted(
        path.relative_to(directory).as_posix()
        for path in directory.rglob("*")
        if (ignored_directory is None or not path.is_relative_to(ignored_directory))
        and path.is_file()
    )
    for path in paths:
        yield path, next((pattern for pattern, rule in rules if rule.fullmatch(path)), None)


def checksum(path: Path) -> str:
    with path.open("rb") as stream:
        return stream_checksum(stream)


def stream_checksum(stream: BinaryIO) -> str:
    """Hash the bytes available in an open binary stream."""
    return "sha256:" + hashlib.file_digest(stream, "sha256").hexdigest()
