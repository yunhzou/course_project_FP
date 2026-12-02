"""Manage hardware blueprints in a local data directory."""

import argparse
import fcntl
import json
import os
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import UUID, uuid4


@dataclass(frozen=True)
class Requirement:
    resource_type: str
    resource_count: int


@dataclass(frozen=True)
class ConstrainedRequirement(Requirement):
    capabilities: tuple[str, ...]


@dataclass(frozen=True)
class Definition:
    name: str
    requirement_sets: tuple[Requirement, ...]


@dataclass(frozen=True)
class Blueprint:
    uuid: UUID
    definition: Definition
    created_at: datetime


@dataclass(frozen=True)
class Invalid:
    violations: tuple[str, ...]


def parse_requirement(raw: object, index: int) -> Requirement | Invalid:
    path = f"requirement_sets[{index}]"
    if not isinstance(raw, dict):
        return Invalid((f"{path} must be an object",))

    resource_type = raw.get("resource_type")
    count = raw.get("resource_count")
    capabilities = raw.get("capabilities", [])
    type_valid = isinstance(resource_type, str)
    count_valid = type(count) is int and count >= 1
    capabilities_valid = isinstance(capabilities, list) and all(
        isinstance(capability, str) for capability in capabilities
    )
    supported = {"resource_type", "resource_count", "capabilities"}
    violations = (
        (() if type_valid else (f"{path}.resource_type must be a string",))
        + (() if count_valid else (f"{path}.resource_count must be a positive integer",))
        + (() if capabilities_valid else (f"{path}.capabilities must be an array of strings",))
        + tuple(f"{path} contains unsupported key {key!r}" for key in sorted(raw.keys() - supported))
    )
    if violations:
        return Invalid(violations)
    if "capabilities" in raw:
        return ConstrainedRequirement(resource_type, count, tuple(capabilities))
    return Requirement(resource_type, count)


def parse_definition(raw: object) -> Definition | Invalid:
    if not isinstance(raw, dict):
        return Invalid(("The blueprint must be a JSON object",))

    name = raw.get("name")
    requirements = raw.get("requirement_sets")
    name_errors = () if isinstance(name, str) and name else (
        "name must be a non-empty string",
    )
    if not isinstance(requirements, list) or not requirements:
        return Invalid(name_errors + ("requirement_sets must be a non-empty array",))

    parsed = tuple(parse_requirement(item, index) for index, item in enumerate(requirements))
    violations = name_errors + tuple(
        violation
        for item in parsed
        if isinstance(item, Invalid)
        for violation in item.violations
    )
    if violations:
        return Invalid(violations)
    return Definition(name, tuple(item for item in parsed if isinstance(item, Requirement)))


def reject_json_constant(constant: str) -> None:
    raise ValueError(f"{constant} is not JSON")


def parse_json(source: str) -> object | Invalid:
    try:
        return json.loads(source, parse_constant=reject_json_constant)
    except (ValueError, RecursionError):
        return Invalid(("Input must be valid JSON",))


def timestamp(value: datetime) -> str:
    return value.isoformat(timespec="seconds").replace("+00:00", "Z")


def parse_stored_blueprint(raw: object) -> Blueprint | Invalid:
    if not isinstance(raw, dict):
        return Invalid(("Stored blueprint must be a JSON object",))
    definition = parse_definition(raw)
    if isinstance(definition, Invalid):
        return definition

    try:
        identifier = UUID(raw["uuid"])
        created_at = datetime.fromisoformat(raw["created_at"])
        if (
            identifier.version == 4
            and str(identifier) == raw["uuid"]
            and created_at.tzinfo == timezone.utc
            and timestamp(created_at) == raw["created_at"]
        ):
            return Blueprint(identifier, definition, created_at)
    except (KeyError, TypeError, ValueError, AttributeError):
        pass
    return Invalid(("Stored blueprint has an invalid uuid or created_at",))


State = tuple[Blueprint, ...]


def parse_state(source: str) -> State | Invalid:
    raw = parse_json(source)
    if not isinstance(raw, list):
        return Invalid(("Stored blueprints must be a JSON array",))
    parsed = tuple(map(parse_stored_blueprint, raw))
    violations = tuple(
        violation for item in parsed if isinstance(item, Invalid) for violation in item.violations
    )
    if violations:
        return Invalid(violations)
    return tuple(item for item in parsed if isinstance(item, Blueprint))


@dataclass(frozen=True)
class Conflict:
    name: str


@dataclass(frozen=True)
class MissingIdentifier:
    identifier: str


@dataclass(frozen=True)
class MissingNames:
    names: tuple[str, ...]


@dataclass(frozen=True)
class Added:
    state: State
    blueprint: Blueprint


@dataclass(frozen=True)
class Deleted:
    state: State
    count: int


Result = State | Blueprint | Added | Deleted | Invalid | Conflict | MissingIdentifier | MissingNames
Operation = Callable[[State], Result]


def create(state: State, blueprint: Blueprint) -> Added | Conflict:
    if any(item.definition.name == blueprint.definition.name for item in state):
        return Conflict(blueprint.definition.name)
    return Added((*state, blueprint), blueprint)


def list_blueprints(state: State) -> State:
    return tuple(sorted(state, key=lambda item: (item.created_at, item.definition.name, str(item.uuid))))


def get(state: State, identifier: str) -> Blueprint | MissingIdentifier:
    return next((item for item in state if str(item.uuid) == identifier), MissingIdentifier(identifier))


def delete(state: State, identifier: str) -> Deleted | MissingIdentifier:
    found = get(state, identifier)
    if isinstance(found, MissingIdentifier):
        return found
    return Deleted(tuple(item for item in state if item.uuid != found.uuid), 1)


def delete_names(state: State, names: tuple[str, ...]) -> Deleted | MissingNames:
    existing = frozenset(item.definition.name for item in state)
    missing = tuple(name for name in names if name not in existing)
    if missing:
        return MissingNames(missing)
    selected = frozenset(names)
    remaining = tuple(item for item in state if item.definition.name not in selected)
    return Deleted(remaining, len(state) - len(remaining))


def requirement_json(requirement: Requirement) -> dict:
    fields = {
        "resource_type": requirement.resource_type,
        "resource_count": requirement.resource_count,
    }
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


class ArgumentError(Exception):
    pass


class ArgumentParser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, add_help=False, allow_abbrev=False, **kwargs)

    def error(self, message: str) -> None:
        raise ArgumentError(message)


def parse_args(arguments: list[str]) -> argparse.Namespace:
    parser = ArgumentParser()
    parser.add_argument("--data-dir", required=True, type=Path)
    resources = parser.add_subparsers(required=True)
    blueprint = resources.add_parser("blueprint")
    commands = blueprint.add_subparsers(dest="command", required=True)
    commands.add_parser("create")
    commands.add_parser("list")
    commands.add_parser("get").add_argument("uuid")
    deletion = commands.add_parser("delete").add_mutually_exclusive_group(required=True)
    deletion.add_argument("uuid", nargs="?")
    deletion.add_argument("--names")
    return parser.parse_args(arguments)


def read_state(data_dir: Path) -> State | Invalid:
    try:
        source = (data_dir / "blueprints.json").read_text(encoding="utf-8")
    except FileNotFoundError:
        return ()
    return parse_state(source)


def write_state(data_dir: Path, state: State) -> None:
    output = NamedTemporaryFile(mode="w", encoding="utf-8", dir=data_dir, delete=False)
    temporary = Path(output.name)
    try:
        with output:
            json.dump(list(map(blueprint_json, state)), output)
            output.flush()
            os.fsync(output.fileno())
        temporary.replace(data_dir / "blueprints.json")
    finally:
        temporary.unlink(missing_ok=True)


def prepare_operation(args: argparse.Namespace) -> Operation | Invalid:
    match args.command:
        case "create":
            raw = parse_json(sys.stdin.buffer.read().decode("utf-8"))
            if isinstance(raw, Invalid):
                return raw
            definition = parse_definition(raw)
            if isinstance(definition, Invalid):
                return definition
            blueprint = Blueprint(uuid4(), definition, datetime.now(timezone.utc).replace(microsecond=0))
            return lambda state: create(state, blueprint)
        case "list":
            return list_blueprints
        case "get":
            identifier = args.uuid
            return lambda state: get(state, identifier)
        case "delete" if args.names is not None:
            names = tuple(args.names.split(","))
            return lambda state: delete_names(state, names)
        case "delete":
            identifier = args.uuid
            return lambda state: delete(state, identifier)


def run(arguments: list[str]) -> Result:
    args = parse_args(arguments)
    operation = prepare_operation(args)
    if isinstance(operation, Invalid):
        return operation

    data_dir = args.data_dir
    data_dir.mkdir(parents=True, exist_ok=True)
    with (data_dir / ".forge.lock").open("a", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = read_state(data_dir)
        if isinstance(state, Invalid):
            return state
        result = operation(state)
        if isinstance(result, (Added, Deleted)):
            write_state(data_dir, result.state)
        return result


def render(result: Result) -> tuple[int, dict | list]:
    match result:
        case Invalid(violations):
            return 1, {"error": "validation_error", "detail": "; ".join(violations)}
        case Conflict(name):
            return 1, {"error": "conflict", "detail": f'Blueprint name "{name}" already exists'}
        case MissingIdentifier(identifier):
            return 1, {"error": "not_found", "detail": f'Blueprint "{identifier}" was not found'}
        case MissingNames(names):
            return 1, {"error": "not_found", "detail": list(names)}
        case Added(_, blueprint) | (Blueprint() as blueprint):
            return 0, blueprint_json(blueprint)
        case Deleted(_, count):
            return 0, {"deleted": count}
        case tuple() as blueprints:
            return 0, list(map(blueprint_json, blueprints))


def main() -> int:
    sys.set_int_max_str_digits(0)
    try:
        result = run(sys.argv[1:])
    except (ArgumentError, OSError, UnicodeError) as error:
        result = Invalid((str(error),))
    code, payload = render(result)
    print(json.dumps(payload))
    return code


if __name__ == "__main__":
    sys.exit(main())
