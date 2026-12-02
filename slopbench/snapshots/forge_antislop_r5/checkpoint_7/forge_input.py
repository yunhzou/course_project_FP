"""Common JSON input and command errors for Forge."""

import json
import re
from collections.abc import Mapping
from typing import BinaryIO


LOWERCASE_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")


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


def required_string(data: Mapping[str, object], key: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value:
        raise ForgeError("validation_error", f"{key} must be a non-empty string")
    return value


def parse_filters(expressions: list[str]) -> list[tuple[str, str]]:
    filters = []
    for expression in expressions:
        key, separator, value = expression.partition("=")
        if not separator:
            raise ForgeError(
                "validation_error", f"Invalid filter {expression!r}. Expected key=value"
            )
        filters.append((key, value))
    return filters


def matches_filter(record: Mapping[str, object], key: str, expected: str) -> bool:
    match record.get(key, ...):
        case str() | int() as value:
            return str(value) == expected
        case None:
            return expected == "null"
        case _:
            return False
