import json
import os
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from functools import partial
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Callable, Generic, TypeVar
from uuid import UUID, uuid4

from fcntl import LOCK_EX, flock


class ErrorKind(str, Enum):
    VALIDATION = "validation_error"
    NOT_FOUND = "not_found"
    CONFLICT = "conflict"


@dataclass(frozen=True)
class Error:
    kind: ErrorKind
    detail: str


T = TypeVar("T")


@dataclass(frozen=True)
class Ok(Generic[T]):
    value: T


Result = Ok[T] | Error


@dataclass(frozen=True)
class Requirement:
    resource_type: str
    resource_count: int


@dataclass(frozen=True)
class ConstrainedRequirement(Requirement):
    capabilities: tuple[str, ...]


@dataclass(frozen=True)
class BlueprintInput:
    name: str
    requirement_sets: tuple[Requirement, ...]


@dataclass(frozen=True)
class Blueprint:
    definition: BlueprintInput
    uuid: UUID
    created_at: datetime


Catalog = tuple[Blueprint, ...]


@dataclass(frozen=True)
class Create:
    pass


@dataclass(frozen=True)
class ListBlueprints:
    pass


@dataclass(frozen=True)
class Get:
    identifier: str


@dataclass(frozen=True)
class DeleteOne:
    identifier: str


@dataclass(frozen=True)
class DeleteNames:
    names: tuple[str, ...]


Command = Create | ListBlueprints | Get | DeleteOne | DeleteNames


@dataclass(frozen=True)
class Invocation:
    data_dir: Path
    command: Command


@dataclass(frozen=True)
class Deleted:
    count: int


Payload = Blueprint | Catalog | Deleted


@dataclass(frozen=True)
class Change:
    catalog: Catalog
    payload: Blueprint | Deleted


Operation = Callable[[Catalog], Result[Payload | Change]]


def invalid(detail: str) -> Error:
    return Error(ErrorKind.VALIDATION, detail)


def reject_json_constant(token: str) -> None:
    raise ValueError(f"Invalid JSON constant {token}")


def decode_json(source: str) -> Result[object]:
    try:
        return Ok(json.loads(source, parse_constant=reject_json_constant))
    except (ValueError, RecursionError) as error:
        return invalid(f"Invalid JSON: {error}")


def parse_requirement(raw: object, index: int) -> Result[Requirement]:
    path = f"requirement_sets[{index}]"
    if not isinstance(raw, dict):
        return invalid(f"{path} must be an object")

    resource_type = raw.get("resource_type")
    resource_count = raw.get("resource_count")
    resource_type_ok = isinstance(resource_type, str)
    resource_count_ok = type(resource_count) is int and resource_count >= 1
    has_capabilities = "capabilities" in raw
    capabilities = raw.get("capabilities")
    capabilities_ok = isinstance(capabilities, list) and all(
        isinstance(capability, str) for capability in capabilities
    )
    unsupported = tuple(
        f"{path} contains unsupported key {key!r}"
        for key in raw
        if key not in ("resource_type", "resource_count", "capabilities")
    )
    constraints = (
        (resource_type_ok, f"{path}.resource_type must be present and a string"),
        (resource_count_ok, f"{path}.resource_count must be present and a positive integer"),
        (not has_capabilities or capabilities_ok, f"{path}.capabilities must be an array of strings"),
    )
    failures = tuple(detail for valid, detail in constraints if not valid) + unsupported
    if failures:
        return invalid(". ".join(failures))
    if has_capabilities:
        return Ok(ConstrainedRequirement(resource_type, resource_count, tuple(capabilities)))
    return Ok(Requirement(resource_type, resource_count))


def parse_blueprint_input(raw: object) -> Result[BlueprintInput]:
    if not isinstance(raw, dict):
        return invalid("Input must be a JSON object with name and requirement_sets fields")

    name = raw.get("name")
    name_errors = (
        () if isinstance(name, str) and name else ("name must be present and a non-empty string",)
    )
    requirement_sets = raw.get("requirement_sets")
    if not isinstance(requirement_sets, list) or not requirement_sets:
        requirement_error = "requirement_sets must be present and a non-empty array"
        return invalid(". ".join((*name_errors, requirement_error)))

    parsed_sets = tuple(parse_requirement(value, index) for index, value in enumerate(requirement_sets))
    failures = name_errors + tuple(result.detail for result in parsed_sets if isinstance(result, Error))
    if failures:
        return invalid(". ".join(failures))
    return Ok(BlueprintInput(name, tuple(result.value for result in parsed_sets if isinstance(result, Ok))))


def timestamp(value: datetime) -> str:
    return value.isoformat(timespec="seconds").replace("+00:00", "Z")


def parse_stored_blueprint(raw: object) -> Result[Blueprint]:
    if not isinstance(raw, dict):
        return invalid("Stored blueprint must be a JSON object")
    definition = parse_blueprint_input(raw)
    if isinstance(definition, Error):
        return definition
    identifier = raw.get("uuid")
    created_at = raw.get("created_at")
    if not isinstance(identifier, str) or not isinstance(created_at, str):
        return invalid("Stored blueprints require a UUID and a creation timestamp")
    try:
        parsed_uuid = UUID(identifier)
        parsed_time = datetime.strptime(created_at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return invalid("Stored blueprint has an invalid UUID or creation timestamp")
    if parsed_uuid.version != 4 or str(parsed_uuid) != identifier or timestamp(parsed_time) != created_at:
        return invalid("Stored blueprint has an invalid UUID or creation timestamp")
    return Ok(Blueprint(definition.value, parsed_uuid, parsed_time))


def parse_catalog(source: str) -> Result[Catalog]:
    decoded = decode_json(source)
    if isinstance(decoded, Error):
        return decoded
    if not isinstance(decoded.value, list):
        return invalid("Stored blueprints must be a JSON array")
    parsed = tuple(map(parse_stored_blueprint, decoded.value))
    failure = next((result for result in parsed if isinstance(result, Error)), None)
    if failure is not None:
        return failure
    return Ok(tuple(result.value for result in parsed if isinstance(result, Ok)))


def create_blueprint(blueprint: Blueprint, catalog: Catalog) -> Result[Change]:
    name = blueprint.definition.name
    if any(existing.definition.name == name for existing in catalog):
        return Error(ErrorKind.CONFLICT, f"Blueprint name already exists: {name!r}")
    return Ok(Change(catalog + (blueprint,), blueprint))


def list_blueprints(catalog: Catalog) -> Ok[Catalog]:
    return Ok(tuple(sorted(catalog, key=lambda item: (item.created_at, item.definition.name, item.uuid))))


def get_blueprint(identifier: str, catalog: Catalog) -> Result[Blueprint]:
    blueprint = next((item for item in catalog if str(item.uuid) == identifier), None)
    if blueprint is None:
        return Error(ErrorKind.NOT_FOUND, f"Blueprint not found: {identifier!r}")
    return Ok(blueprint)


def remove_blueprints(catalog: Catalog, identifiers: frozenset[UUID]) -> Ok[Change]:
    remaining = tuple(item for item in catalog if item.uuid not in identifiers)
    return Ok(Change(remaining, Deleted(len(catalog) - len(remaining))))


def delete_one(identifier: str, catalog: Catalog) -> Result[Change]:
    blueprint = get_blueprint(identifier, catalog)
    if isinstance(blueprint, Error):
        return blueprint
    return remove_blueprints(catalog, frozenset((blueprint.value.uuid,)))


def delete_names(names: tuple[str, ...], catalog: Catalog) -> Result[Change]:
    index = {item.definition.name: item.uuid for item in catalog}
    unresolved = tuple(name for name in names if name not in index)
    if unresolved:
        return Error(ErrorKind.NOT_FOUND, f"Blueprint names not found: {json.dumps(unresolved, ensure_ascii=False)}")
    return remove_blueprints(catalog, frozenset(index[name] for name in names))


def requirement_json(requirement: Requirement) -> dict:
    fields = {"resource_type": requirement.resource_type, "resource_count": requirement.resource_count}
    if isinstance(requirement, ConstrainedRequirement):
        return {**fields, "capabilities": list(requirement.capabilities)}
    return fields


def blueprint_json(blueprint: Blueprint) -> dict:
    return {
        "uuid": str(blueprint.uuid),
        "name": blueprint.definition.name,
        "requirement_sets": list(map(requirement_json, blueprint.definition.requirement_sets)),
        "created_at": timestamp(blueprint.created_at),
    }


def response_json(response: Payload | Error) -> dict | list:
    match response:
        case Error(kind, detail):
            return {"error": kind.value, "detail": detail}
        case Blueprint():
            return blueprint_json(response)
        case Deleted(count):
            return {"deleted": count}
        case tuple():
            return list(map(blueprint_json, response))


def parse_command(arguments: list[str]) -> Result[Command]:
    match arguments:
        case ["blueprint", "create"]:
            return Ok(Create())
        case ["blueprint", "list"]:
            return Ok(ListBlueprints())
        case ["blueprint", "get", identifier] | ["blueprint", "get", "--", identifier]:
            return Ok(Get(identifier))
        case ["blueprint", "delete", "--names", names]:
            return Ok(DeleteNames(tuple(names.split(","))))
        case ["blueprint", "delete", option] if option.startswith("--names="):
            return Ok(DeleteNames(tuple(option.removeprefix("--names=").split(","))))
        case ["blueprint", "delete", identifier] if identifier != "--names":
            return Ok(DeleteOne(identifier))
        case ["blueprint", "delete", "--", identifier]:
            return Ok(DeleteOne(identifier))
        case _:
            return invalid("Expected blueprint create, list, get <uuid>, delete <uuid>, or delete --names <names>")


def parse_arguments(arguments: list[str]) -> Result[Invocation]:
    match arguments:
        case ["--data-dir", directory, *command_args]:
            pass
        case [option, *command_args] if option.startswith("--data-dir="):
            directory = option.removeprefix("--data-dir=")
        case _:
            return invalid("--data-dir <path> is required")
    command = parse_command(command_args)
    if isinstance(command, Error):
        return command
    return Ok(Invocation(Path(directory), command.value))


def prepare_operation(command: Command) -> Result[Operation]:
    match command:
        case Create():
            decoded = decode_json(sys.stdin.read())
            if isinstance(decoded, Error):
                return decoded
            blueprint_input = parse_blueprint_input(decoded.value)
            if isinstance(blueprint_input, Error):
                return blueprint_input
            now = datetime.now(timezone.utc).replace(microsecond=0)
            return Ok(partial(create_blueprint, Blueprint(blueprint_input.value, uuid4(), now)))
        case ListBlueprints():
            return Ok(list_blueprints)
        case Get(identifier):
            return Ok(partial(get_blueprint, identifier))
        case DeleteOne(identifier):
            return Ok(partial(delete_one, identifier))
        case DeleteNames(names):
            return Ok(partial(delete_names, names))


def read_catalog(path: Path) -> Result[Catalog]:
    try:
        return parse_catalog(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return Ok(())


def write_catalog(path: Path, catalog: Catalog) -> None:
    contents = json.dumps(list(map(blueprint_json, catalog)))
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as temporary:
        staged = Path(temporary.name)
        try:
            temporary.write(contents + "\n")
            temporary.flush()
            os.fsync(temporary.fileno())
            temporary.close()
            os.replace(staged, path)
        finally:
            staged.unlink(missing_ok=True)


def run(invocation: Invocation) -> Result[Payload]:
    operation = prepare_operation(invocation.command)
    if isinstance(operation, Error):
        return operation
    directory = invocation.data_dir
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / ".forge.lock").open("a", encoding="utf-8") as lock:
        flock(lock.fileno(), LOCK_EX)
        path = directory / "blueprints.json"
        catalog = read_catalog(path)
        if isinstance(catalog, Error):
            return catalog
        result = operation.value(catalog.value)
        if isinstance(result, Error):
            return result
        if isinstance(result.value, Change):
            write_catalog(path, result.value.catalog)
            return Ok(result.value.payload)
        return Ok(result.value)


def main(arguments: list[str]) -> int:
    if hasattr(sys, "set_int_max_str_digits"):
        sys.set_int_max_str_digits(0)
    invocation = parse_arguments(arguments)
    try:
        result = invocation if isinstance(invocation, Error) else run(invocation.value)
    except (OSError, UnicodeError, ValueError) as error:
        result = invalid(str(error))
    if isinstance(result, Error):
        print(json.dumps(response_json(result)))
        return 1
    print(json.dumps(response_json(result.value)))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
