"""Blueprint input validation."""

import json
from typing import BinaryIO, TypedDict


class Blueprint(TypedDict):
    uuid: str
    name: str
    requirement_sets: list[dict[str, object]]
    created_at: str


class ForgeError(Exception):
    """An error with a category and detail for the CLI response."""

    def __init__(self, category: str, detail: str):
        super().__init__(detail)
        self.category = category
        self.detail = detail


REQUIREMENT_KEYS = {"resource_type", "resource_count", "capabilities"}


def requirement_errors(requirement_sets: object) -> list[str]:
    if not isinstance(requirement_sets, list) or not requirement_sets:
        return ["requirement_sets must be a non-empty array"]

    errors = []
    for index, requirement in enumerate(requirement_sets):
        path = f"requirement_sets[{index}]"
        if not isinstance(requirement, dict):
            errors.append(f"{path} must be an object")
            continue

        unsupported = sorted(requirement.keys() - REQUIREMENT_KEYS)
        if unsupported:
            errors.append(f"{path} contains unsupported keys {', '.join(map(repr, unsupported))}")
        if not isinstance(requirement.get("resource_type"), str):
            errors.append(f"{path}.resource_type must be a string")

        count = requirement.get("resource_count")
        if type(count) is not int or count < 1:
            errors.append(f"{path}.resource_count must be a positive integer")

        if "capabilities" in requirement:
            capabilities = requirement["capabilities"]
            if not isinstance(capabilities, list) or not all(
                isinstance(capability, str) for capability in capabilities
            ):
                errors.append(f"{path}.capabilities must be an array of strings")
    return errors


def reject_json_constant(token: str) -> None:
    raise ValueError(f"{token} is not a JSON value")


def read_blueprint(source: BinaryIO) -> tuple[str, list[dict[str, object]]]:
    try:
        data = json.load(source, parse_constant=reject_json_constant)
    except (ValueError, RecursionError) as error:
        raise ForgeError("validation_error", f"Invalid JSON ({error})") from error

    if not isinstance(data, dict):
        raise ForgeError("validation_error", "Blueprint input must be a JSON object")

    errors = []
    name = data.get("name")
    if not isinstance(name, str) or not name:
        errors.append("name must be a non-empty string")
    errors.extend(requirement_errors(data.get("requirement_sets")))
    if errors:
        raise ForgeError("validation_error", ". ".join(errors))
    return data["name"], data["requirement_sets"]
