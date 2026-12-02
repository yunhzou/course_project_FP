"""Allocation records and create input validation."""

from typing import BinaryIO, TypedDict

from forge_input import ForgeError, read_json


class Allocation(TypedDict):
    uuid: str
    blueprint_name: str
    requirement_set_index: int
    binding_status: str
    assignment_id: str | None
    created_at: str


def read_allocation_blueprint_name(source: BinaryIO) -> str:
    data = read_json(source)
    if not isinstance(data, dict):
        raise ForgeError("validation_error", "Allocation input must be a JSON object")
    name = data.get("blueprint_name")
    if not isinstance(name, str) or not name:
        raise ForgeError(
            "validation_error", "blueprint_name must be present and a non-empty string"
        )
    return name
