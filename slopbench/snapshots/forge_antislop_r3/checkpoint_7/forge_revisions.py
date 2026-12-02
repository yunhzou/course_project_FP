"""Parse CLI revisions and enforce minimum revisions for gated features."""

import argparse
import re

from forge_errors import ForgeError


SUPPORTED_REVISIONS = ("1.0", "1.1", "1.2")
MIN_REVISION = SUPPORTED_REVISIONS[0]
MAX_REVISION = SUPPORTED_REVISIONS[-1]
REVISION_PATTERN = re.compile(r"([0-9]+)\.([0-9]+)")


def parse_revision(value: str) -> str:
    if value == "latest":
        return MAX_REVISION
    match = REVISION_PATTERN.fullmatch(value)
    if match is None:
        raise ForgeError("parse_error", f"Invalid revision: {value!r}")
    revision = ".".join(component.lstrip("0") or "0" for component in match.groups())
    if revision not in SUPPORTED_REVISIONS:
        raise ForgeError("unsupported_revision", f"Unsupported revision: {value}")
    return revision


def supports_revision(revision: str, minimum: str) -> bool:
    return SUPPORTED_REVISIONS.index(revision) >= SUPPORTED_REVISIONS.index(minimum)


def require_revision(revision: str, minimum: str, feature: str) -> None:
    if not supports_revision(revision, minimum):
        raise ForgeError("revision_too_low", f"{feature} requires revision {minimum}")


class RevisionParser(argparse.ArgumentParser):
    """Extract the revision before command parsing so errors carry it too."""

    def __init__(self) -> None:
        super().__init__(add_help=False)
        self.add_argument(
            "--revision",
            default=MIN_REVISION,
            type=parse_revision,
            help=f"Behavior revision ({MIN_REVISION} through {MAX_REVISION}, or latest)",
        )

    def error(self, message: str) -> None:
        raise ForgeError("parse_error", message)
