"""Common JSON input and command errors for Forge."""

import json
from typing import BinaryIO


class ForgeError(Exception):
    """An error with a category and detail for the CLI response."""

    def __init__(self, category: str, detail: str):
        super().__init__(detail)
        self.category = category
        self.detail = detail


def reject_json_constant(token: str) -> None:
    raise ValueError(f"{token} is not a JSON value")


def read_json(source: BinaryIO) -> object:
    try:
        return json.load(source, parse_constant=reject_json_constant)
    except (ValueError, RecursionError) as error:
        raise ForgeError("validation_error", f"Invalid JSON ({error})") from error
