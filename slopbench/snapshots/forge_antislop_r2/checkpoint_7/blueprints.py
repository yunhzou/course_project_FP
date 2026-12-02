"""Blueprint input validation and resource types."""

from typing import BinaryIO, NotRequired, TypedDict

from forge_input import ForgeError, read_json


class RequirementSet(TypedDict):
    resource_type: str
    resource_count: int
    capabilities: NotRequired[list[str]]


class BlueprintInput(TypedDict):
    name: str
    requirement_sets: list[RequirementSet]


class Blueprint(BlueprintInput):
    uuid: str
    created_at: str


def read_blueprint(source: BinaryIO) -> BlueprintInput:
    """Read a blueprint and report every invalid field in one error."""
    data = read_json(source)
    if not isinstance(data, dict):
        raise ForgeError("validation_error", "Blueprint input must be a JSON object")

    errors: list[str] = []
    name = data.get("name")
    if not isinstance(name, str) or not name:
        errors.append("name must be present and a non-empty string")

    requirements = data.get("requirement_sets")
    if isinstance(requirements, list) and requirements:
        for index, requirement in enumerate(requirements):
            errors.extend(requirement_errors(requirement, index))
    else:
        errors.append("requirement_sets must be present and a non-empty array")

    if errors:
        raise ForgeError("validation_error", ". ".join(errors))
    return {"name": name, "requirement_sets": requirements}


def requirement_errors(requirement: object, index: int) -> list[str]:
    path = f"requirement_sets[{index}]"
    if not isinstance(requirement, dict):
        return [f"{path} must be an object"]

    errors: list[str] = []
    for key in sorted(requirement.keys() - RequirementSet.__annotations__.keys()):
        errors.append(f"{path} contains unsupported key {key!r}")
    if not isinstance(requirement.get("resource_type"), str):
        errors.append(f"{path}.resource_type must be present and a string")
    count = requirement.get("resource_count")
    if type(count) is not int or count < 1:
        errors.append(f"{path}.resource_count must be present and a positive integer")
    if "capabilities" in requirement:
        capabilities = requirement["capabilities"]
        if not isinstance(capabilities, list) or not all(
            isinstance(value, str) for value in capabilities
        ):
            errors.append(f"{path}.capabilities must be an array of strings")
    return errors
