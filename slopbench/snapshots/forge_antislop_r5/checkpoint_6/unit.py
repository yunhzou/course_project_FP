"""Unit records and create validation."""

from typing import BinaryIO, TypedDict

from forge_input import ForgeError, read_json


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
    data = read_json(source)
    if not isinstance(data, dict):
        raise ForgeError("validation_error", "Unit input must be a JSON object")

    errors = []
    for key in ("category", "manufacturer", "host", "parent_uuid"):
        if key == "parent_uuid" and key not in data:
            continue
        value = data.get(key)
        if not isinstance(value, str) or not value:
            errors.append(f"{key} must be a non-empty string")

    capacity = data.get("capacity")
    if type(capacity) is not int or capacity < 0:
        errors.append("capacity must be a non-negative integer")

    capabilities = data.get("capabilities", [])
    if not isinstance(capabilities, list) or not all(
        isinstance(capability, str) for capability in capabilities
    ):
        errors.append("capabilities must be an array of strings")

    for key in ("uuid", "status", "module_uuids", "created_at", "reserved_capacity"):
        if key in data:
            errors.append(f"{key} is system-assigned")

    if errors:
        raise ForgeError("validation_error", ". ".join(errors))
    return UnitInput(
        category=data["category"],
        manufacturer=data["manufacturer"],
        host=data["host"],
        capacity=data["capacity"],
        parent_uuid=data.get("parent_uuid"),
        capabilities=sorted(set(capabilities)),
    )
