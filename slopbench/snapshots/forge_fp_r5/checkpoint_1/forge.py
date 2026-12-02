from __future__ import annotations

import argparse
import fcntl
import json
import os
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import cast
from uuid import UUID, uuid4


class ErrorKind(str, Enum):
    VALIDATION = "validation_error"
    NOT_FOUND = "not_found"
    CONFLICT = "conflict"


@dataclass(frozen=True)
class Error:
    kind: ErrorKind
    detail: str


def validation_error(detail: str) -> Error:
    return Error(ErrorKind.VALIDATION, detail)


@dataclass(frozen=True)
class Requirement:
    resource_type: str
    resource_count: int


@dataclass(frozen=True)
class ConstrainedRequirement(Requirement):
    capabilities: tuple[str, ...]


@dataclass(frozen=True)
class BlueprintSpec:
    name: str
    requirement_sets: tuple[Requirement, ...]


@dataclass(frozen=True)
class Blueprint:
    uuid: UUID
    spec: BlueprintSpec
    created_at: datetime


@dataclass(frozen=True)
class Create:
    blueprint: Blueprint


@dataclass(frozen=True)
class ListBlueprints:
    pass


@dataclass(frozen=True)
class Get:
    identifier: str


@dataclass(frozen=True)
class Delete:
    identifier: str


@dataclass(frozen=True)
class DeleteNames:
    names: tuple[str, ...]


@dataclass(frozen=True)
class Deleted:
    count: int


@dataclass(frozen=True)
class Change:
    state: tuple[Blueprint, ...]
    response: Blueprint | Deleted


State = tuple[Blueprint, ...]
Operation = Create | ListBlueprints | Get | Delete | DeleteNames
Response = Blueprint | State | Deleted | Error


def parse_requirement(raw: object, index: int) -> Requirement | tuple[str, ...]:
    path = f"requirement_sets[{index}]"
    if not isinstance(raw, dict):
        return (f"{path} must be an object",)

    resource_type = raw.get("resource_type")
    resource_count = raw.get("resource_count")
    capabilities = raw.get("capabilities")
    unsupported = raw.keys() - {"resource_type", "resource_count", "capabilities"}
    errors = tuple(f"{path} contains unsupported key {key!r}" for key in sorted(unsupported))
    if not isinstance(resource_type, str):
        errors += (f"{path}.resource_type must be present and a string",)
    if type(resource_count) is not int or resource_count < 1:
        errors += (f"{path}.resource_count must be present and a positive integer",)
    if "capabilities" in raw and (
        not isinstance(capabilities, list)
        or not all(isinstance(item, str) for item in capabilities)
    ):
        errors += (f"{path}.capabilities must be an array of strings",)
    if errors:
        return errors
    if isinstance(capabilities, list):
        return ConstrainedRequirement(
            cast(str, resource_type), cast(int, resource_count), tuple(capabilities)
        )
    return Requirement(cast(str, resource_type), cast(int, resource_count))


def parse_spec(raw: object) -> BlueprintSpec | Error:
    if not isinstance(raw, dict):
        return validation_error("Blueprint input must be a JSON object")

    name = raw.get("name")
    requirement_sets = raw.get("requirement_sets")
    name_errors = () if isinstance(name, str) and name else (
        "name must be present and a non-empty string",
    )
    if not isinstance(requirement_sets, list) or not requirement_sets:
        errors = name_errors + ("requirement_sets must be present and a non-empty array",)
        return validation_error(". ".join(errors))

    parsed = tuple(parse_requirement(item, index) for index, item in enumerate(requirement_sets))
    errors = name_errors + tuple(
        message for item in parsed if isinstance(item, tuple) for message in item
    )
    if errors:
        return validation_error(". ".join(errors))
    return BlueprintSpec(
        cast(str, name), tuple(item for item in parsed if isinstance(item, Requirement))
    )


def decode_json(raw: bytes) -> object | Error:
    def reject_constant(token: str) -> None:
        raise ValueError(f"{token} is not a JSON constant")

    try:
        return json.loads(raw, parse_constant=reject_constant)
    except (ValueError, RecursionError):
        return validation_error("Input is not valid JSON")


def timestamp_text(timestamp: datetime) -> str:
    return timestamp.isoformat(timespec="seconds").replace("+00:00", "Z")


def parse_record(raw: object) -> Blueprint | Error:
    if not isinstance(raw, dict):
        return validation_error("Stored blueprint must be an object")
    spec = parse_spec(raw)
    if isinstance(spec, Error):
        return spec
    identifier = raw.get("uuid")
    timestamp = raw.get("created_at")
    if not isinstance(identifier, str) or not isinstance(timestamp, str):
        return validation_error("Stored blueprint requires a UUID and creation timestamp")
    try:
        uuid = UUID(identifier)
        created_at = datetime.fromisoformat(timestamp)
    except ValueError:
        return validation_error("Stored blueprint has an invalid UUID or creation timestamp")
    if uuid.version != 4 or str(uuid) != identifier or not timestamp.endswith("Z") or (
        timestamp_text(created_at) != timestamp
    ):
        return validation_error("Stored blueprint has an invalid UUID or creation timestamp")
    return Blueprint(uuid, spec, created_at)


def parse_state(raw: bytes) -> State | Error:
    decoded = decode_json(raw)
    if not isinstance(decoded, list):
        return validation_error("Stored blueprints must be a valid JSON array")
    records = tuple(map(parse_record, decoded))
    for record in records:
        if isinstance(record, Error):
            return record
    return tuple(record for record in records if isinstance(record, Blueprint))


def lookup(state: State, identifier: str) -> Blueprint | Error:
    return next(
        (blueprint for blueprint in state if str(blueprint.uuid) == identifier),
        Error(ErrorKind.NOT_FOUND, f"Blueprint not found for identifier {identifier!r}"),
    )


def remove(state: State, identifiers: frozenset[UUID]) -> Change:
    remaining = tuple(blueprint for blueprint in state if blueprint.uuid not in identifiers)
    return Change(remaining, Deleted(len(state) - len(remaining)))


def delete_names(state: State, names: tuple[str, ...]) -> Change | Error:
    by_name = {blueprint.spec.name: blueprint.uuid for blueprint in state}
    unresolved = tuple(name for name in names if name not in by_name)
    if unresolved:
        return Error(ErrorKind.NOT_FOUND, f"Blueprint names not found: {list(unresolved)!r}")
    return remove(state, frozenset(by_name[name] for name in names))


def sort_key(blueprint: Blueprint) -> tuple[datetime, str, str]:
    return blueprint.created_at, blueprint.spec.name, str(blueprint.uuid)


def apply_operation(state: State, operation: Operation) -> Response | Change:
    match operation:
        case Create(blueprint):
            name = blueprint.spec.name
            if any(existing.spec.name == name for existing in state):
                return Error(ErrorKind.CONFLICT, f"Blueprint name already exists: {name!r}")
            return Change((*state, blueprint), blueprint)
        case ListBlueprints():
            return tuple(sorted(state, key=sort_key))
        case Get(identifier):
            return lookup(state, identifier)
        case Delete(identifier):
            found = lookup(state, identifier)
            if isinstance(found, Error):
                return found
            return remove(state, frozenset((found.uuid,)))
        case DeleteNames(names):
            return delete_names(state, names)


def requirement_json(requirement: Requirement) -> dict[str, object]:
    return {
        "resource_type": requirement.resource_type,
        "resource_count": requirement.resource_count,
        **(
            {"capabilities": list(requirement.capabilities)}
            if isinstance(requirement, ConstrainedRequirement)
            else {}
        ),
    }


def blueprint_json(blueprint: Blueprint) -> dict[str, object]:
    return {
        "uuid": str(blueprint.uuid),
        "name": blueprint.spec.name,
        "requirement_sets": list(map(requirement_json, blueprint.spec.requirement_sets)),
        "created_at": timestamp_text(blueprint.created_at),
    }


def response_json(response: Response) -> dict[str, object] | list[dict[str, object]]:
    match response:
        case Error(kind, detail):
            return {"error": kind.value, "detail": detail}
        case Deleted(count):
            return {"deleted": count}
        case Blueprint():
            return blueprint_json(response)
        case tuple():
            return list(map(blueprint_json, response))


class ArgumentError(Exception):
    pass


class JsonArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise ArgumentError(message)


def parse_arguments(arguments: list[str]) -> argparse.Namespace:
    parser = JsonArgumentParser(add_help=False, allow_abbrev=False)
    parser.add_argument("--data-dir", required=True, type=Path)
    groups = parser.add_subparsers(required=True)
    blueprint = groups.add_parser("blueprint", add_help=False, allow_abbrev=False)
    commands = blueprint.add_subparsers(dest="command", required=True)
    commands.add_parser("create", add_help=False, allow_abbrev=False)
    commands.add_parser("list", add_help=False, allow_abbrev=False)
    get = commands.add_parser("get", add_help=False, allow_abbrev=False)
    get.add_argument("identifier")
    delete = commands.add_parser("delete", add_help=False, allow_abbrev=False)
    targets = delete.add_mutually_exclusive_group(required=True)
    targets.add_argument("identifier", nargs="?")
    targets.add_argument("--names")
    return parser.parse_args(arguments)


def read_operation(arguments: argparse.Namespace) -> Operation | Error:
    match arguments.command:
        case "create":
            decoded = decode_json(sys.stdin.buffer.read())
            if isinstance(decoded, Error):
                return decoded
            spec = parse_spec(decoded)
            if isinstance(spec, Error):
                return spec
            created_at = datetime.now(timezone.utc).replace(microsecond=0)
            return Create(Blueprint(uuid4(), spec, created_at))
        case "list":
            return ListBlueprints()
        case "get":
            return Get(arguments.identifier)
        case "delete":
            if arguments.names is not None:
                return DeleteNames(tuple(arguments.names.split(",")))
            return Delete(arguments.identifier)


def read_state(path: Path) -> State | Error:
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return ()
    return parse_state(raw)


def write_state(path: Path, state: State) -> None:
    payload = json.dumps(response_json(state))
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, delete=False
    ) as stream:
        temporary_path = Path(stream.name)
        try:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(temporary_path, path)
        finally:
            temporary_path.unlink(missing_ok=True)


def run(data_dir: Path, operation: Operation) -> Response:
    data_dir.mkdir(parents=True, exist_ok=True)
    state_path = data_dir / "blueprints.json"
    with (data_dir / ".forge.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = read_state(state_path)
        if isinstance(state, Error):
            return state
        result = apply_operation(state, operation)
        if isinstance(result, Change):
            write_state(state_path, result.state)
            return result.response
        return result


def main(arguments: list[str]) -> int:
    if hasattr(sys, "set_int_max_str_digits"):
        sys.set_int_max_str_digits(0)
    try:
        parsed = parse_arguments(arguments)
        operation = read_operation(parsed)
        response = operation if isinstance(operation, Error) else run(parsed.data_dir, operation)
    except (ArgumentError, OSError, ValueError) as error:
        response = validation_error(str(error))
    print(json.dumps(response_json(response)))
    return int(isinstance(response, Error))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
