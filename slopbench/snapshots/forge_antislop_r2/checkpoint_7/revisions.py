"""Negotiate Forge revisions before parsing command-specific arguments."""

import argparse
import re
from enum import IntEnum

from forge_input import ForgeError


class Revision(IntEnum):
    V1_0 = 0
    V1_1 = 1
    V1_2 = 2

    def __str__(self) -> str:
        return f"1.{self.value}"


MIN_REVISION = min(Revision)
MAX_REVISION = max(Revision)
REVISION_OPTIONS = argparse.ArgumentParser(
    add_help=False, allow_abbrev=False, exit_on_error=False
)
REVISION_OPTIONS.add_argument("--revision", action="append", metavar="VALUE")


def negotiate_revision(argv: list[str]) -> tuple[Revision, list[str]]:
    """Extract the global option wherever it occurs and retain the other arguments."""
    try:
        options, remaining = REVISION_OPTIONS.parse_known_args(argv)
    except argparse.ArgumentError as error:
        raise ForgeError("parse_error", str(error)) from error

    revision = MIN_REVISION
    for value in options.revision or ():
        revision = parse_revision(value)
    return revision, remaining


def parse_revision(value: str) -> Revision:
    if value == "latest":
        return MAX_REVISION
    match = re.fullmatch(r"([0-9]+)\.([0-9]+)", value)
    if match is None:
        raise ForgeError("parse_error", f"Invalid revision: {value!r}")

    major, minor = (component.lstrip("0") or "0" for component in match.groups())
    normalized = f"{major}.{minor}"
    for revision in Revision:
        if str(revision) == normalized:
            return revision
    raise ForgeError("unsupported_revision", f"Unsupported revision: {value!r}")


def require_revision(active: Revision, minimum: Revision, feature: str) -> None:
    if active < minimum:
        raise ForgeError("revision_too_low", f"{feature} requires revision {minimum}")
