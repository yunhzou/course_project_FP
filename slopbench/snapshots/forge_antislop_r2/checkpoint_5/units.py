"""Unit records, creation payloads, and filter expressions."""

from typing import BinaryIO, TypedDict

from forge_input import ForgeError, read_json


UNIT_NAMED_FILTERS = ("category", "manufacturer", "host")


class UnitInput(TypedDict):
    category: str
    manufacturer: str
    host: str
    capacity: int
    parent_uuid: str | None
    capabilities: list[str]


class Unit(UnitInput):
    uuid: str
    status: str
    module_uuids: list[str]
    created_at: str
    reserved_capacity: int


def read_unit(source: BinaryIO) -> UnitInput:
    """Validate every submitted field before checking whether the parent exists."""
    data = read_json(source)
    if not isinstance(data, dict):
        raise ForgeError("validation_error", "Unit input must be a JSON object")

    errors = []
    for field in UNIT_NAMED_FILTERS:
        value = data.get(field)
        if not isinstance(value, str) or not value:
            errors.append(f"{field} must be present and a non-empty string")

    capacity = data.get("capacity")
    if type(capacity) is not int or capacity < 0:
        errors.append("capacity must be present and a non-negative integer")

    parent_uuid = data.get("parent_uuid")
    if "parent_uuid" in data and (not isinstance(parent_uuid, str) or not parent_uuid):
        errors.append("parent_uuid must be a non-empty string when provided")

    capabilities = data.get("capabilities", [])
    if not isinstance(capabilities, list) or not all(
        isinstance(capability, str) for capability in capabilities
    ):
        errors.append("capabilities must be an array of strings when provided")

    for field in ("uuid", "status", "module_uuids", "created_at"):
        if field in data:
            errors.append(f"{field} is system-assigned")

    if errors:
        raise ForgeError("validation_error", ". ".join(errors))
    return UnitInput(
        category=data["category"],
        manufacturer=data["manufacturer"],
        host=data["host"],
        capacity=capacity,
        parent_uuid=parent_uuid,
        capabilities=sorted(set(capabilities)),
    )


def parse_unit_filters(expressions: list[str]) -> list[tuple[str, str]]:
    filters = []
    for expression in expressions:
        field, separator, value = expression.partition("=")
        if not separator:
            raise ForgeError("validation_error", f"Unit filter must use key=value: {expression!r}")
        filters.append((field, value))
    return filters


def matches_unit_filter(unit: Unit, field: str, expected: str) -> bool:
    value = unit.get(field)
    if value is None:
        return field in unit and expected == "null"
    return isinstance(value, (str, int)) and str(value) == expected
