"""Find source files and match source-relative POSIX exclusion globs."""

import re
from fnmatch import translate
from pathlib import Path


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
