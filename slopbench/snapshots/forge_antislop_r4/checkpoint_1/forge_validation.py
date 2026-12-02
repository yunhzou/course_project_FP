"""Read blueprint definitions and collect input validation errors."""

import json
import sys
from typing import Any

from forge_errors import ForgeError


REQUIREMENT_KEYS = {"resource_type", "resource_count", "capabilities"}


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"{value} is not a JSON value")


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
    try:
        data = json.loads(sys.stdin.buffer.read(), parse_constant=_reject_json_constant)
    except (ValueError, RecursionError) as exc:
        raise ForgeError("validation_error", f"Invalid JSON: {exc}") from exc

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
