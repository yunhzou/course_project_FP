"""Allocation input validation and blueprint expansion."""

from datetime import datetime, timezone
from typing import BinaryIO, NotRequired, TypedDict
from uuid import uuid4

from blueprint import Blueprint
from forge_input import ForgeError, read_json
from forge_revision import Revision


class Allocation(TypedDict):
    uuid: str
    blueprint_name: str
    requirement_set_index: int
    binding_status: str
    assignment_id: str | None
    created_at: str
    tenant_id: NotRequired[str | None]


def read_allocation_blueprint_name(source: BinaryIO) -> str:
    data = read_json(source)
    if not isinstance(data, dict):
        raise ForgeError("validation_error", "Allocation input must be a JSON object")

    name = data.get("blueprint_name")
    if not isinstance(name, str) or not name:
        raise ForgeError("validation_error", "blueprint_name must be a non-empty string")
    return name


def read_allocation_binding(
    source: BinaryIO, revision: Revision
) -> tuple[str, dict[str, str], str | None]:
    data = read_json(source)
    if not isinstance(data, dict):
        raise ForgeError("validation_error", "Binding input must be a JSON object")

    tenant_id = None
    if "tenant_id" in data:
        revision.require(Revision.V1_1, "tenant_id in allocation bind")
        tenant_id = data["tenant_id"]
        if not isinstance(tenant_id, str):
            raise ForgeError("validation_error", "tenant_id must be a string")

    assignment_id = data.get("assignment_id")
    if not isinstance(assignment_id, str) or not assignment_id:
        raise ForgeError("validation_error", "assignment_id must be a non-empty string")

    operations = data.get("allocations")
    if not isinstance(operations, dict) or not operations:
        raise ForgeError("validation_error", "allocations must be a non-empty object")

    for uuid, operation in operations.items():
        if operation not in ("add", "remove"):
            raise ForgeError("invalid_operation", f"Invalid binding operation for allocation {uuid!r}")
    return assignment_id, operations, tenant_id


def expand_blueprint(blueprint: Blueprint) -> list[Allocation]:
    created_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    allocations = []
    for index, requirement in enumerate(blueprint["requirement_sets"]):
        capabilities = requirement.get("capabilities")
        count = 2 if isinstance(capabilities, list) and "category=TYPE_A" in capabilities else 1
        for _ in range(count):
            allocations.append(Allocation(
                uuid=str(uuid4()),
                blueprint_name=blueprint["name"],
                requirement_set_index=index,
                binding_status="unbound",
                assignment_id=None,
                created_at=created_at,
            ))
    return allocations
