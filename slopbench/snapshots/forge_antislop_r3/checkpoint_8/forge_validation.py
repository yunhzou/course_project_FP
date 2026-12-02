"""Read and validate Forge command inputs."""

import json
import re
from typing import Any, TextIO

from forge_errors import ForgeError
from forge_revisions import require_revision


REQUIREMENT_KEYS = {"resource_type", "resource_count", "capabilities"}
UNIT_TEXT_FIELDS = ("category", "manufacturer", "host")
UNIT_SYSTEM_FIELDS = ("uuid", "status", "module_uuids", "created_at")
LOWERCASE_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def reject_constant(value: str) -> None:
    """Reject non-JSON numeric constants accepted by Python's decoder."""
    raise ValueError(f"{value} is not a JSON value")


def validate_requirement(value: Any, index: int) -> list[str]:
    """Report all violations in one requirement set."""
    field = f"requirement_sets[{index}]"
    if not isinstance(value, dict):
        return [f"{field} must be an object"]

    errors = []
    unsupported = value.keys() - REQUIREMENT_KEYS
    if unsupported:
        keys = ", ".join(repr(key) for key in sorted(unsupported))
        errors.append(f"{field} contains unsupported keys: {keys}")
    if not isinstance(value.get("resource_type"), str):
        errors.append(f"{field}.resource_type must be a string")
    count = value.get("resource_count")
    if type(count) is not int or count < 1:
        errors.append(f"{field}.resource_count must be a positive integer")
    if "capabilities" in value:
        capabilities = value["capabilities"]
        if not isinstance(capabilities, list) or any(
            not isinstance(item, str) for item in capabilities
        ):
            errors.append(f"{field}.capabilities must be an array of strings")
    return errors


def read_json(source: TextIO) -> Any:
    try:
        return json.load(source, parse_constant=reject_constant)
    except (ValueError, RecursionError) as error:
        raise ForgeError("validation_error", f"Invalid JSON: {error}") from error


def read_blueprint(source: TextIO) -> dict[str, Any]:
    """Return the user-defined fields after collecting validation errors."""
    definition = read_json(source)
    if not isinstance(definition, dict):
        raise ForgeError("validation_error", "Blueprint input must be a JSON object")

    errors = []
    name = definition.get("name")
    if not isinstance(name, str) or not name:
        errors.append("name must be a non-empty string")

    requirements = definition.get("requirement_sets")
    if not isinstance(requirements, list) or not requirements:
        errors.append("requirement_sets must be a non-empty array")
    else:
        for index, requirement in enumerate(requirements):
            errors.extend(validate_requirement(requirement, index))

    if errors:
        raise ForgeError("validation_error", ". ".join(errors))
    return {"name": name, "requirement_sets": requirements}


def read_unit(source: TextIO) -> dict[str, Any]:
    """Validate the unit definition before checking its parent in storage."""
    payload = read_json(source)
    if not isinstance(payload, dict):
        raise ForgeError("validation_error", "Unit input must be a JSON object")

    errors = []
    text_fields = UNIT_TEXT_FIELDS + (("parent_uuid",) if "parent_uuid" in payload else ())
    for field in text_fields:
        value = payload.get(field)
        if not isinstance(value, str) or not value:
            errors.append(f"{field} must be a non-empty string")

    capacity = payload.get("capacity")
    if type(capacity) is not int or capacity < 0:
        errors.append("capacity must be a non-negative integer")
    capabilities = payload.get("capabilities", [])
    if not isinstance(capabilities, list) or any(
        not isinstance(item, str) for item in capabilities
    ):
        errors.append("capabilities must be an array of strings")
    errors.extend(f"{field} is system-assigned" for field in UNIT_SYSTEM_FIELDS if field in payload)

    if errors:
        raise ForgeError("validation_error", ". ".join(errors))
    return {
        **{field: payload[field] for field in UNIT_TEXT_FIELDS},
        "parent_uuid": payload.get("parent_uuid"),
        "capacity": capacity,
        "capabilities": capabilities,
    }


def read_filters(expressions: list[str], resource: str) -> list[tuple[str, str]]:
    filters = []
    for expression in expressions:
        field, separator, value = expression.partition("=")
        if not separator:
            raise ForgeError(
                "validation_error", f"{resource} filter must use key=value: {expression!r}"
            )
        filters.append((field, value))
    return filters


def read_module(source: TextIO) -> tuple[str, str, str | None]:
    payload = read_json(source)
    if not isinstance(payload, dict):
        raise ForgeError("validation_error", "Module input must be a JSON object")
    unit_uuid = require_text(payload, "unit_uuid")
    component_type = require_text(payload, "component_type")
    image = payload.get("firmware_image")
    return unit_uuid, component_type, validate_image(image) if image is not None else None


def read_tag(source: TextIO) -> tuple[str, str, str]:
    payload = read_json(source)
    if not isinstance(payload, dict):
        raise ForgeError("validation_error", "Tag input must be a JSON object")
    return (
        require_text(payload, "module_uuid"),
        require_text(payload, "key"),
        require_text(payload, "value"),
    )


def require_text(payload: dict[str, Any], field: str) -> str:
    value = payload.get(field)
    if not isinstance(value, str) or not value:
        raise ForgeError("validation_error", f"{field} must be a non-empty string")
    return value


def validate_image(image: Any) -> str:
    if not isinstance(image, str) or not LOWERCASE_UUID.fullmatch(image):
        raise ForgeError("invalid_image", "Firmware image must be a lowercase UUID")
    return image


def read_allocation_blueprint_name(source: TextIO) -> str:
    payload = read_json(source)
    if not isinstance(payload, dict):
        raise ForgeError("validation_error", "Allocation input must be a JSON object")
    name = payload.get("blueprint_name")
    if not isinstance(name, str) or not name:
        raise ForgeError("validation_error", "blueprint_name must be a non-empty string")
    return name


def read_allocation_binding(
    source: TextIO, revision: str
) -> tuple[str, dict[str, str], str | None]:
    """Validate the binding payload before checking the allocation store."""
    payload = read_json(source)
    if not isinstance(payload, dict):
        raise ForgeError("validation_error", "Binding input must be a JSON object")

    tenant_id = payload.get("tenant_id")
    if "tenant_id" in payload:
        require_revision(revision, "1.1", "tenant_id in allocation bind")
        if not isinstance(tenant_id, str):
            raise ForgeError("validation_error", "tenant_id must be a string")

    assignment_id = payload.get("assignment_id")
    allocations = payload.get("allocations")
    if not isinstance(assignment_id, str) or not assignment_id:
        raise ForgeError("validation_error", "assignment_id must be a non-empty string")
    try:
        assignment_id.encode("utf-8")
    except UnicodeEncodeError as error:
        raise ForgeError("validation_error", "assignment_id must contain valid Unicode") from error
    if not isinstance(allocations, dict) or not allocations:
        raise ForgeError("validation_error", "allocations must be a non-empty object")

    for identifier, operation in allocations.items():
        if operation not in ("add", "remove"):
            raise ForgeError(
                "invalid_operation", f"Invalid operation for allocation: {identifier}"
            )
    return assignment_id, allocations, tenant_id
