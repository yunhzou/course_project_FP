"""Read and validate Forge command payloads."""

import json
import re
import sys
from typing import Any

from forge_errors import ForgeError
from forge_revision import TENANT_ID_REVISION, Revision, require_revision


REQUIREMENT_KEYS = {"resource_type", "resource_count", "capabilities"}
LOWERCASE_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"{value} is not a JSON value")


def _read_json() -> Any:
    try:
        return json.loads(sys.stdin.buffer.read(), parse_constant=_reject_json_constant)
    except (ValueError, RecursionError) as exc:
        raise ForgeError("validation_error", f"Invalid JSON: {exc}") from exc


def _validate_requirement(requirement: object, index: int, errors: list[str]) -> None:
    path = f"requirement_sets[{index}]"
    if not isinstance(requirement, dict):
        errors.append(f"{path} must be an object")
        return

    unsupported = requirement.keys() - REQUIREMENT_KEYS
    if unsupported:
        errors.append(f"{path} contains unsupported keys: {json.dumps(sorted(unsupported))}")
    if not isinstance(requirement.get("resource_type"), str):
        errors.append(f"{path}.resource_type is required and must be a string")

    count = requirement.get("resource_count")
    if type(count) is not int or count < 1:
        errors.append(f"{path}.resource_count is required and must be a positive integer")

    if "capabilities" in requirement:
        capabilities = requirement["capabilities"]
        if not isinstance(capabilities, list) or any(
            not isinstance(value, str) for value in capabilities
        ):
            errors.append(f"{path}.capabilities must be an array of strings")


def read_blueprint() -> tuple[str, list[dict[str, Any]]]:
    """Read and validate stdin, returning only the caller-settable fields."""
    data = _read_json()
    if not isinstance(data, dict):
        raise ForgeError("validation_error", "Blueprint input must be a JSON object")

    errors: list[str] = []
    if not isinstance(data.get("name"), str) or not data["name"]:
        errors.append("name is required and must be a non-empty string")

    requirements = data.get("requirement_sets")
    if not isinstance(requirements, list) or not requirements:
        errors.append("requirement_sets is required and must be a non-empty array")
    else:
        for index, requirement in enumerate(requirements):
            _validate_requirement(requirement, index, errors)

    if errors:
        raise ForgeError("validation_error", "; ".join(errors))
    return data["name"], data["requirement_sets"]


def read_allocation_blueprint_name() -> str:
    """Read the blueprint name for an allocation create command."""
    data = _read_json()
    if not isinstance(data, dict):
        raise ForgeError("validation_error", "Allocation input must be a JSON object")
    name = data.get("blueprint_name")
    if not isinstance(name, str) or not name:
        raise ForgeError("validation_error", "blueprint_name is required and must be a non-empty string")
    return name


def read_allocation_binding(revision: Revision) -> tuple[str, dict[str, str], str | None]:
    """Read the assignment and validate all operations before looking up allocations."""
    data = _read_json()
    if not isinstance(data, dict):
        raise ForgeError("validation_error", "Binding input must be a JSON object")

    tenant_id = data.get("tenant_id")
    if "tenant_id" in data:
        require_revision(revision, TENANT_ID_REVISION, "tenant_id in allocation bind")
        if not isinstance(tenant_id, str):
            raise ForgeError("validation_error", "tenant_id must be a string")

    assignment_id = data.get("assignment_id")
    if not isinstance(assignment_id, str) or not assignment_id:
        raise ForgeError("validation_error", "assignment_id is required and must be a non-empty string")
    operations = data.get("allocations")
    if not isinstance(operations, dict) or not operations:
        raise ForgeError("validation_error", "allocations is required and must be a non-empty object")

    for identifier, operation in operations.items():
        if operation not in ("add", "remove"):
            raise ForgeError("invalid_operation", f"Expected add or remove for allocation {identifier}")
    return assignment_id, operations, tenant_id


def read_unit() -> tuple[str, str, str, int, str | None, list[str]]:
    """Read the caller-settable fields and report all invalid fields together."""
    data = _read_json()
    if not isinstance(data, dict):
        raise ForgeError("validation_error", "Unit input must be a JSON object")

    errors = []
    for field in ("category", "manufacturer", "host"):
        value = data.get(field)
        if not isinstance(value, str) or not value:
            errors.append(f"{field} is required and must be a non-empty string")

    capacity = data.get("capacity")
    if type(capacity) is not int or capacity < 0:
        errors.append("capacity is required and must be a non-negative integer")

    parent_uuid = data.get("parent_uuid")
    if "parent_uuid" in data and (not isinstance(parent_uuid, str) or not parent_uuid):
        errors.append("parent_uuid must be a non-empty string")

    capabilities = data.get("capabilities", [])
    if not isinstance(capabilities, list) or any(not isinstance(value, str) for value in capabilities):
        errors.append("capabilities must be an array of strings")

    for field in ("uuid", "status", "module_uuids", "created_at"):
        if field in data:
            errors.append(f"{field} is system-assigned")

    if errors:
        raise ForgeError("validation_error", "; ".join(errors))
    return data["category"], data["manufacturer"], data["host"], capacity, parent_uuid, capabilities


def _required_string(data: dict[str, Any], field: str) -> str:
    value = data.get(field)
    if not isinstance(value, str) or not value:
        raise ForgeError("validation_error", f"{field} is required and must be a non-empty string")
    return value


def validate_image(value: object) -> str:
    """Return a firmware image UUID after checking its exact format."""
    if not isinstance(value, str) or LOWERCASE_UUID.fullmatch(value) is None:
        raise ForgeError("invalid_image", "Firmware image must be a lowercase UUID")
    return value


def read_module() -> tuple[str, str, str | None]:
    data = _read_json()
    if not isinstance(data, dict):
        raise ForgeError("validation_error", "Module input must be a JSON object")
    unit_uuid = _required_string(data, "unit_uuid")
    component_type = _required_string(data, "component_type")
    image = data.get("firmware_image")
    return unit_uuid, component_type, validate_image(image) if image is not None else None


def read_tag() -> tuple[str, str, str]:
    data = _read_json()
    if not isinstance(data, dict):
        raise ForgeError("validation_error", "Tag input must be a JSON object")
    return (
        _required_string(data, "module_uuid"),
        _required_string(data, "key"),
        _required_string(data, "value"),
    )


def parse_filters(expressions: list[str]) -> list[tuple[str, str]]:
    filters = []
    for expression in expressions:
        field, separator, value = expression.partition("=")
        if not separator:
            raise ForgeError("validation_error", f"Expected a key=value filter: {expression!r}")
        filters.append((field, value))
    return filters
