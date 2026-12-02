"""Allocation input validation and blueprint expansion."""

from datetime import datetime, timezone
from typing import BinaryIO, TypedDict
from uuid import uuid4

from blueprint import Blueprint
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
        raise ForgeError("validation_error", "blueprint_name must be a non-empty string")
    return name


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
