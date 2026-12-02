"""Blueprint input validation and errors reported by the CLI."""

from datetime import datetime, timezone
from typing import Any
from uuid import uuid4


class ForgeError(Exception):
    """An error with a category suitable for the CLI response."""

    def __init__(self, category: str, detail: str) -> None:
        super().__init__(detail)
        self.category = category


REQUIREMENT_FIELDS = {"resource_type", "resource_count", "capabilities"}


def requirement_errors(requirement: object, index: int) -> list[str]:
    path = f"requirement_sets[{index}]"
    if not isinstance(requirement, dict):
        return [f"{path} must be an object"]

    errors = [
        f"{path} has unsupported key {key!r}"
        for key in sorted(requirement.keys() - REQUIREMENT_FIELDS)
    ]
    if not isinstance(requirement.get("resource_type"), str):
        errors.append(f"{path}.resource_type is required and must be a string")

    count = requirement.get("resource_count")
    if type(count) is not int or count < 1:
        errors.append(
            f"{path}.resource_count is required and must be a positive integer"
        )

    if "capabilities" in requirement:
        capabilities = requirement["capabilities"]
        if not isinstance(capabilities, list) or any(
            not isinstance(capability, str) for capability in capabilities
        ):
            errors.append(f"{path}.capabilities must be an array of strings")

    return errors


def new_blueprint(payload: Any) -> dict[str, Any]:
    """Validate all independent fields before assigning generated values."""
    if not isinstance(payload, dict):
        raise ForgeError("validation_error", "Blueprint input must be a JSON object")

    errors: list[str] = []
    name = payload.get("name")
    if not isinstance(name, str) or not name:
        errors.append("name is required and must be a non-empty string")

    requirements = payload.get("requirement_sets")
    if not isinstance(requirements, list) or not requirements:
        errors.append("requirement_sets is required and must be a non-empty array")
    else:
        for index, requirement in enumerate(requirements):
            errors.extend(requirement_errors(requirement, index))

    if errors:
        raise ForgeError("validation_error", ". ".join(errors))

    return {
        "uuid": str(uuid4()),
        "name": name,
        "requirement_sets": requirements,
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
