"""Negotiate the CLI revision and check feature requirements."""

import re

from blueprints import ForgeError

Revision = tuple[int, int]
MIN_REVISION: Revision = (1, 0)
MAX_REVISION: Revision = (1, 2)


def format_revision(revision: Revision) -> str:
    return f"{revision[0]}.{revision[1]}"


def negotiate(arguments: list[str]) -> tuple[Revision, list[str]]:
    """Extract the global option before parsing commands so errors carry a revision."""
    revision = MIN_REVISION
    remaining = []
    tokens = iter(arguments)
    for token in tokens:
        if token == "--":
            remaining.append(token)
            remaining.extend(tokens)
            break

        option, separator, value = token.partition("=")
        if option != "--revision":
            remaining.append(token)
            continue

        if not separator:
            value = next(tokens, "")
        if value == "latest":
            revision = MAX_REVISION
            continue

        match = re.fullmatch(r"([0-9]+)\.([0-9]+)", value)
        if match is None:
            raise ForgeError("parse_error", "--revision requires a value in major.minor format")

        revision = (int(match[1]), int(match[2]))
        if revision[0] != MIN_REVISION[0] or not MIN_REVISION <= revision <= MAX_REVISION:
            raise ForgeError("unsupported_revision", f"Unsupported revision {value!r}")

    return revision, remaining


def require(revision: Revision, minimum: Revision, feature: str) -> None:
    if revision < minimum:
        raise ForgeError("revision_too_low", f"{feature} requires revision {format_revision(minimum)}")
