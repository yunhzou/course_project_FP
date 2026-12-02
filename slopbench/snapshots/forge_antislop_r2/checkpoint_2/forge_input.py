"""Shared JSON input handling for Forge commands."""

import json
from typing import BinaryIO


class ForgeError(Exception):
    """An error with a category suitable for the CLI response."""

    def __init__(self, category: str, detail: str) -> None:
        super().__init__(detail)
        self.category = category


def reject_json_constant(value: str) -> None:
    raise ValueError(f"{value} is not a JSON value")


def read_json(source: BinaryIO) -> object:
    try:
        return json.load(source, parse_constant=reject_json_constant)
    except (ValueError, RecursionError) as error:
        raise ForgeError("validation_error", f"Invalid JSON: {error}") from error
