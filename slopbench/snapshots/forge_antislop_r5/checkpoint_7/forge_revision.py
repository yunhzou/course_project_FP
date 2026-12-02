"""Revision negotiation and feature requirements for the Forge CLI."""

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

    def require(self, minimum: "Revision", feature: str) -> None:
        if self < minimum:
            raise ForgeError("revision_too_low", f"{feature} requires revision {minimum}")


MIN_REVISION = Revision.V1_0
MAX_REVISION = Revision.V1_2
SUPPORTED_REVISIONS = {str(revision): revision for revision in Revision}


def parse_revision(value: str) -> Revision:
    if value == "latest":
        return MAX_REVISION

    match = re.fullmatch(r"([0-9]+)\.([0-9]+)", value)
    if match is None:
        raise ForgeError("parse_error", f"Invalid revision {value!r}. Expected <major>.<minor>")

    major, minor = (component.lstrip("0") or "0" for component in match.groups())
    revision = SUPPORTED_REVISIONS.get(f"{major}.{minor}")
    if revision is None:
        raise ForgeError("unsupported_revision", f"Unsupported revision {value!r}")
    return revision


def negotiate_revision(argv: list[str]) -> tuple[Revision, list[str]]:
    """Consume the global flag before command parsing so errors carry the revision."""
    parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False, exit_on_error=False)
    parser.add_argument("--revision", default=MIN_REVISION, type=parse_revision)
    try:
        args, remaining = parser.parse_known_args(argv)
    except argparse.ArgumentError as error:
        raise ForgeError("parse_error", str(error)) from error
    return args.revision, remaining
