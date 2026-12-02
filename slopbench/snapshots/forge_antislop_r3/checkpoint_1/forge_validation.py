"""Read and validate blueprint definitions."""

import json
from typing import Any, TextIO

from forge_errors import ForgeError


REQUIREMENT_KEYS = {"resource_type", "resource_count", "capabilities"}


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


def read_blueprint(source: TextIO) -> dict[str, Any]:
    """Return the user-defined fields after collecting validation errors."""
    try:
        definition = json.load(source, parse_constant=reject_constant)
    except (ValueError, RecursionError) as error:
        raise ForgeError("validation_error", f"Invalid JSON: {error}") from error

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
