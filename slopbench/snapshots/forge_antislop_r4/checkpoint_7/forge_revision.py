"""Negotiate Forge behavior revisions and enforce feature minimums."""

import re

from forge_errors import ForgeError

Revision = tuple[int, int]

MIN_REVISION: Revision = (1, 0)
MAX_REVISION: Revision = (1, 2)
TENANT_ID_REVISION: Revision = (1, 1)
BLUEPRINT_NAME_REVISION: Revision = (1, 2)
REVISION_PATTERN = re.compile(r"([0-9]+)\.([0-9]+)")


def format_revision(revision: Revision) -> str:
    return f"{revision[0]}.{revision[1]}"


def parse_revision(value: str) -> Revision:
    """Resolve a revision flag value to its numeric components."""
    if value == "latest":
        return MAX_REVISION
    match = REVISION_PATTERN.fullmatch(value)
    if match is None:
        raise ForgeError("parse_error", f"Invalid revision: {value!r}; expected <major>.<minor> or latest")
    revision = (int(match[1]), int(match[2]))
    if not MIN_REVISION <= revision <= MAX_REVISION:
        raise ForgeError("unsupported_revision", f"Unsupported revision: {format_revision(revision)}")
    return revision


def require_revision(revision: Revision, minimum: Revision, feature: str) -> None:
    if revision < minimum:
        raise ForgeError("revision_too_low", f"{feature} requires revision {format_revision(minimum)}")
