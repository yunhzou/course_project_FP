"""Walk mounted sources and compile exclusion globs for POSIX paths."""

import fnmatch
import re
from pathlib import Path


_GLOB_TOKEN = re.compile(r"(?<![^/])\*{2,}/|\*+|\?|\[!?\]?[^\]]*\]|.", re.DOTALL)
_GLOB_REGEX = {"*": "[^/]*", "?": "[^/]"}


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


def relative_files(directory: Path) -> list[str]:
    """Return file paths relative to the source, sorted as POSIX strings."""

    return sorted(
        path.relative_to(directory).as_posix()
        for path in directory.rglob("*")
        if path.is_file()
    )


def source_files(mount: Path, source: str) -> list[str]:
    """List the sorted relative paths for a mounted source URI."""
    return relative_files(source_directory(mount, source))
