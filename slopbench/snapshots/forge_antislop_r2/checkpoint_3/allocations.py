"""Allocation records and command input validation."""

from typing import BinaryIO, Literal, TypedDict

from forge_input import ForgeError, read_json


class Allocation(TypedDict):
    uuid: str
    blueprint_name: str
    requirement_set_index: int
    binding_status: str
    assignment_id: str | None
    created_at: str


class BindingRequest(TypedDict):
    assignment_id: str
    allocations: dict[str, Literal["add", "remove"]]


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


def read_binding_request(source: BinaryIO) -> BindingRequest:
    """Validate the payload before checking allocation and assignment state."""
    data = read_json(source)
    if not isinstance(data, dict):
        raise ForgeError("validation_error", "Binding input must be a JSON object")

    assignment_id = data.get("assignment_id")
    if not isinstance(assignment_id, str) or not assignment_id:
        raise ForgeError("validation_error", "assignment_id must be a non-empty string")
    allocations = data.get("allocations")
    if not isinstance(allocations, dict) or not allocations:
        raise ForgeError("validation_error", "allocations must be a non-empty object")

    for uuid, operation in allocations.items():
        if operation not in ("add", "remove"):
            raise ForgeError("invalid_operation", f"Invalid operation for {uuid!r}: {operation!r}")

    return {"assignment_id": assignment_id, "allocations": allocations}
