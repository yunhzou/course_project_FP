"""Shared JSON input and filter handling for Forge commands."""

import json
import re
from collections.abc import Mapping
from typing import BinaryIO


LOWERCASE_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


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


def required_string(data: Mapping[str, object], field: str) -> str:
    value = data.get(field)
    if not isinstance(value, str) or not value:
        raise ForgeError("validation_error", f"{field} must be present and a non-empty string")
    return value


def parse_filters(expressions: list[str], resource: str) -> list[tuple[str, str]]:
    filters = []
    for expression in expressions:
        field, separator, value = expression.partition("=")
        if not separator:
            raise ForgeError("validation_error", f"{resource} filter must use key=value: {expression!r}")
        filters.append((field, value))
    return filters


def matches_filter(record: Mapping[str, object], field: str, expected: str) -> bool:
    value = record.get(field)
    if value is None:
        return field in record and expected == "null"
    return isinstance(value, (str, int)) and str(value) == expected
