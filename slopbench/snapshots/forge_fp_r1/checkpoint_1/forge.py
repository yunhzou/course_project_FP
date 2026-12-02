"""Manage persistent hardware blueprints from the command line."""

from __future__ import annotations

import fcntl
import json
import os
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import cast
from uuid import UUID, uuid4


class ErrorKind(StrEnum):
    VALIDATION = "validation_error"
    NOT_FOUND = "not_found"
    CONFLICT = "conflict"


@dataclass(frozen=True)
class Error:
    error: ErrorKind
    detail: str


@dataclass(frozen=True)
class Requirement:
    resource_type: str
    resource_count: int


@dataclass(frozen=True)
class ConstrainedRequirement(Requirement):
    capabilities: tuple[str, ...]


@dataclass(frozen=True)
class Draft:
    name: str
    requirement_sets: tuple[Requirement, *tuple[Requirement, ...]]


@dataclass(frozen=True)
class Blueprint:
    uuid: UUID
    created_at: datetime
    draft: Draft


@dataclass(frozen=True)
class ReadStdin:
    pass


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


type Query = ListBlueprints | Get
type Mutation = Create | Delete | DeleteNames
type State = tuple[Blueprint, ...]


@dataclass(frozen=True)
class Deleted:
    count: int


@dataclass(frozen=True)
class Change:
    state: State
    response: Blueprint | Deleted


@dataclass(frozen=True)
class Invocation:
    data_dir: Path
    command: ReadStdin | Query | Delete | DeleteNames


def reject_json_constant(token: str) -> object:
    raise ValueError(f"{token} is not a JSON value")


def decode_json(raw: bytes) -> object | Error:
    try:
        return json.loads(raw, parse_constant=reject_json_constant)
    except (ValueError, RecursionError) as exc:
        return Error(ErrorKind.VALIDATION, f"Invalid JSON: {exc}")


def parse_requirement(raw: object, index: int) -> Requirement | tuple[str, ...]:
    path = f"requirement_sets[{index}]"
    if not isinstance(raw, dict):
        return (f"{path} must be an object",)

    resource_type = raw.get("resource_type")
    count = raw.get("resource_count")
    problems = tuple(
        f"{path} contains unsupported key {key!r}"
        for key in raw
        if key not in ("resource_type", "resource_count", "capabilities")
    )
    if not isinstance(resource_type, str):
        problems += (f"{path}.resource_type is required and must be a string",)
    if type(count) is not int or count < 1:
        problems += (f"{path}.resource_count is required and must be a positive integer",)

    if "capabilities" in raw:
        capabilities = raw["capabilities"]
        if not isinstance(capabilities, list) or any(
            not isinstance(item, str) for item in capabilities
        ):
            return problems + (f"{path}.capabilities must be an array of strings",)
        return problems or ConstrainedRequirement(
            cast(str, resource_type), cast(int, count), tuple(capabilities)
        )
    return problems or Requirement(cast(str, resource_type), cast(int, count))


def parse_draft(raw: object) -> Draft | Error:
    if not isinstance(raw, dict):
        return Error(ErrorKind.VALIDATION, "Blueprint input must be a JSON object")

    name = raw.get("name")
    name_problems = (
        () if isinstance(name, str) and name
        else ("name is required and must be a non-empty string",)
    )
    raw_sets = raw.get("requirement_sets")
    if not isinstance(raw_sets, list) or not raw_sets:
        problems = name_problems + ("requirement_sets is required and must be a non-empty array",)
        return Error(ErrorKind.VALIDATION, ". ".join(problems))

    parsed = tuple(parse_requirement(item, index) for index, item in enumerate(raw_sets))
    problems = name_problems + tuple(
        problem for item in parsed if isinstance(item, tuple) for problem in item
    )
    if problems:
        return Error(ErrorKind.VALIDATION, ". ".join(problems))

    return Draft(cast(str, name), cast("tuple[Requirement, *tuple[Requirement, ...]]", parsed))


def parse_stored_blueprint(raw: object) -> Blueprint | Error:
    draft = parse_draft(raw)
    if isinstance(draft, Error):
        return draft
    metadata = cast(dict[str, object], raw)
    identifier = metadata.get("uuid")
    timestamp = metadata.get("created_at")
    error = Error(ErrorKind.VALIDATION, "Stored blueprint has invalid metadata")
    if not isinstance(identifier, str) or not isinstance(timestamp, str):
        return error
    try:
        parsed_uuid = UUID(identifier)
        parsed_time = datetime.fromisoformat(timestamp)
        if parsed_time.tzinfo is None:
            return error
        return Blueprint(parsed_uuid, parsed_time.astimezone(UTC), draft)
    except (ValueError, OverflowError):
        return error


def decode_state(raw: bytes) -> State | Error:
    decoded = decode_json(raw)
    if isinstance(decoded, Error):
        return decoded
    if not isinstance(decoded, list):
        return Error(ErrorKind.VALIDATION, "Stored blueprints must be an array")

    parsed = tuple(map(parse_stored_blueprint, decoded))
    error = next((item for item in parsed if isinstance(item, Error)), None)
    return error if error is not None else tuple(cast(Blueprint, item) for item in parsed)


def missing_identifier(identifier: str) -> Error:
    return Error(ErrorKind.NOT_FOUND, f"No blueprint has UUID {identifier!r}")


def find_blueprint(state: State, identifier: str) -> Blueprint | Error:
    return next(
        (blueprint for blueprint in state if str(blueprint.uuid) == identifier),
        missing_identifier(identifier),
    )


def query(state: State, command: Query) -> Blueprint | State | Error:
    match command:
        case ListBlueprints():
            return tuple(sorted(state, key=lambda item: (
                item.created_at, item.draft.name, str(item.uuid),
            )))
        case Get(identifier):
            return find_blueprint(state, identifier)


def remove_blueprints(state: State, identifiers: frozenset[UUID]) -> Change:
    remaining = tuple(item for item in state if item.uuid not in identifiers)
    return Change(remaining, Deleted(len(state) - len(remaining)))


def delete_names(state: State, names: tuple[str, ...]) -> Change | Error:
    by_name = {item.draft.name: item.uuid for item in state}
    unresolved = tuple(name for name in names if name not in by_name)
    if unresolved:
        return Error(ErrorKind.NOT_FOUND, f"No blueprint matches these names: {json.dumps(unresolved)}")
    return remove_blueprints(state, frozenset(by_name[name] for name in names))


def mutate(state: State, command: Mutation) -> Change | Error:
    match command:
        case Create(blueprint):
            name = blueprint.draft.name
            if any(item.draft.name == name for item in state):
                return Error(ErrorKind.CONFLICT, f"Blueprint name {name!r} already exists")
            return Change((*state, blueprint), blueprint)
        case Delete(identifier):
            found = find_blueprint(state, identifier)
            if isinstance(found, Error):
                return found
            return remove_blueprints(state, frozenset((found.uuid,)))
        case DeleteNames(names):
            return delete_names(state, names)


def encode_requirement(requirement: Requirement) -> dict[str, object]:
    fields = {
        "resource_type": requirement.resource_type,
        "resource_count": requirement.resource_count,
    }
    if isinstance(requirement, ConstrainedRequirement):
        return fields | {"capabilities": requirement.capabilities}
    return fields


def encode_blueprint(blueprint: Blueprint) -> dict[str, object]:
    return {
        "uuid": str(blueprint.uuid),
        "name": blueprint.draft.name,
        "requirement_sets": tuple(map(encode_requirement, blueprint.draft.requirement_sets)),
        "created_at": blueprint.created_at.isoformat(timespec="seconds").replace("+00:00", "Z"),
    }


def encode_response(result: Blueprint | State | Deleted | Error) -> object:
    match result:
        case Blueprint():
            return encode_blueprint(result)
        case Deleted(count):
            return {"deleted": count}
        case Error(kind, detail):
            return {"error": kind, "detail": detail}
        case tuple():
            return tuple(map(encode_blueprint, result))


def parse_invocation(arguments: tuple[str, ...]) -> Invocation | Error:
    match arguments:
        case ("--data-dir", directory, "blueprint", *command):
            pass
        case (option, "blueprint", *command) if option.startswith("--data-dir="):
            directory = option.removeprefix("--data-dir=")
        case _:
            return Error(ErrorKind.VALIDATION, "Expected --data-dir <path> blueprint <command>")

    if not directory:
        return Error(ErrorKind.VALIDATION, "--data-dir requires a path")

    data_dir = Path(directory)
    match command:
        case ("create",):
            return Invocation(data_dir, ReadStdin())
        case ("list",):
            return Invocation(data_dir, ListBlueprints())
        case ("get", identifier) | ("get", "--", identifier):
            return Invocation(data_dir, Get(identifier))
        case ("delete", "--names", names):
            return Invocation(data_dir, DeleteNames(tuple(names.split(","))))
        case ("delete", option) if option.startswith("--names="):
            names = option.removeprefix("--names=")
            return Invocation(data_dir, DeleteNames(tuple(names.split(","))))
        case ("delete", identifier) if identifier != "--names":
            return Invocation(data_dir, Delete(identifier))
        case ("delete", "--", identifier):
            return Invocation(data_dir, Delete(identifier))
        case _:
            return Error(ErrorKind.VALIDATION, "Expected create, list, get <uuid>, delete <uuid>, or delete --names <csv>")


def read_state(path: Path) -> State | Error:
    try:
        return decode_state(path.read_bytes())
    except FileNotFoundError:
        return ()


def write_state(path: Path, state: State) -> None:
    data = json.dumps(tuple(map(encode_blueprint, state)))
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as file:
        temporary_path = Path(file.name)
        try:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
            file.close()
            temporary_path.replace(path)
        finally:
            temporary_path.unlink(missing_ok=True)


def run_mutation(path: Path, command: Mutation) -> Blueprint | Deleted | Error:
    path.parent.mkdir(parents=True, exist_ok=True)
    with (path.parent / ".forge.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = read_state(path)
        if isinstance(state, Error):
            return state
        result = mutate(state, command)
        if isinstance(result, Error):
            return result
        write_state(path, result.state)
        return result.response


def run(invocation: Invocation) -> Blueprint | State | Deleted | Error:
    path = invocation.data_dir / "blueprints.json"
    command = invocation.command
    if isinstance(command, ReadStdin):
        decoded = decode_json(sys.stdin.buffer.read())
        if isinstance(decoded, Error):
            return decoded
        draft = parse_draft(decoded)
        if isinstance(draft, Error):
            return draft
        timestamp = datetime.now(UTC).replace(microsecond=0)
        return run_mutation(path, Create(Blueprint(uuid4(), timestamp, draft)))
    if isinstance(command, (Delete, DeleteNames)):
        return run_mutation(path, command)
    state = read_state(path)
    if isinstance(state, Error):
        return state
    return query(state, command)


def main(arguments: tuple[str, ...]) -> int:
    invocation = parse_invocation(arguments)
    try:
        result = invocation if isinstance(invocation, Error) else run(invocation)
    except OSError as exc:
        result = Error(ErrorKind.VALIDATION, f"Could not complete operation: {exc}")
    print(json.dumps(encode_response(result)))
    return int(isinstance(result, Error))


if __name__ == "__main__":
    # Resource counts have no upper bound in the format.
    sys.set_int_max_str_digits(0)
    sys.exit(main(tuple(sys.argv[1:])))
