import argparse
import json
import sqlite3
import sys
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Protocol
from uuid import UUID, uuid4


class ErrorKind(str, Enum):
    VALIDATION = "validation_error"
    NOT_FOUND = "not_found"
    CONFLICT = "conflict"


@dataclass(frozen=True)
class Error:
    kind: ErrorKind
    detail: str


@dataclass(frozen=True)
class Requirement:
    resource_type: str
    resource_count: int

    def to_json(self) -> dict:
        return {
            "resource_type": self.resource_type,
            "resource_count": self.resource_count,
        }


@dataclass(frozen=True)
class ConstrainedRequirement(Requirement):
    capabilities: tuple[str, ...]

    def to_json(self) -> dict:
        return {**super().to_json(), "capabilities": list(self.capabilities)}


@dataclass(frozen=True)
class Draft:
    name: str
    requirement_sets: tuple[Requirement, ...]


@dataclass(frozen=True)
class Blueprint:
    uuid: UUID
    created_at: datetime
    draft: Draft

    def to_json(self) -> dict:
        return {
            "uuid": str(self.uuid),
            "name": self.draft.name,
            "requirement_sets": [item.to_json() for item in self.draft.requirement_sets],
            "created_at": self.created_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        }


@dataclass(frozen=True)
class Violations:
    details: tuple[str, ...]


def parse_capabilities(value: object, field: str) -> tuple[str, ...] | Violations:
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return tuple(value)
    return Violations((f"{field} must be an array of strings",))


def parse_requirement(value: object, index: int) -> Requirement | Violations:
    field = f"requirement_sets[{index}]"
    if not isinstance(value, dict):
        return Violations((f"{field} must be an object",))

    unknown = value.keys() - {"resource_type", "resource_count", "capabilities"}
    unsupported = tuple(f"{field} contains unsupported key {key!r}" for key in sorted(unknown))
    resource_type = value.get("resource_type")
    resource_count = value.get("resource_count")
    type_errors = () if isinstance(resource_type, str) else (
        f"{field}.resource_type must be present and a string",
    )
    count_errors = () if type(resource_count) is int and resource_count > 0 else (
        f"{field}.resource_count must be present and a positive integer",
    )
    capabilities = (
        parse_capabilities(value["capabilities"], f"{field}.capabilities")
        if "capabilities" in value else None
    )
    capability_errors = capabilities.details if isinstance(capabilities, Violations) else ()
    errors = unsupported + type_errors + count_errors + capability_errors
    if errors:
        return Violations(errors)
    if isinstance(capabilities, tuple):
        return ConstrainedRequirement(resource_type, resource_count, capabilities)
    return Requirement(resource_type, resource_count)


def parse_requirements(value: object) -> tuple[Requirement, ...] | Violations:
    if not isinstance(value, list) or not value:
        return Violations(("requirement_sets must be present and a non-empty array",))
    parsed = tuple(parse_requirement(item, index) for index, item in enumerate(value))
    errors = tuple(detail for item in parsed if isinstance(item, Violations) for detail in item.details)
    if errors:
        return Violations(errors)
    return tuple(item for item in parsed if isinstance(item, Requirement))


def parse_draft(value: object) -> Draft | Error:
    if not isinstance(value, dict):
        return Error(ErrorKind.VALIDATION, "Blueprint input must be a JSON object")
    name = value.get("name")
    name_errors = () if isinstance(name, str) and name else (
        "name must be present and a non-empty string",
    )
    requirements = parse_requirements(value.get("requirement_sets"))
    requirement_errors = requirements.details if isinstance(requirements, Violations) else ()
    errors = name_errors + requirement_errors
    if errors:
        return Error(ErrorKind.VALIDATION, "; ".join(errors))
    return Draft(name, requirements)


State = tuple[Blueprint, ...]


@dataclass(frozen=True)
class Listed:
    blueprints: State

    def to_json(self) -> list[dict]:
        return [item.to_json() for item in self.blueprints]


@dataclass(frozen=True)
class Deleted:
    count: int

    def to_json(self) -> dict:
        return {"deleted": self.count}


@dataclass(frozen=True)
class Write:
    state: State
    response: Blueprint | Deleted


Outcome = Blueprint | Listed | Write | Error


class Command(Protocol):
    def execute(self, state: State) -> Outcome: ...


@dataclass(frozen=True)
class Create:
    blueprint: Blueprint

    def execute(self, state: State) -> Outcome:
        name = self.blueprint.draft.name
        if any(item.draft.name == name for item in state):
            return Error(ErrorKind.CONFLICT, f"Blueprint name already exists: '{name}'")
        return Write((*state, self.blueprint), self.blueprint)


@dataclass(frozen=True)
class ListBlueprints:
    def execute(self, state: State) -> Outcome:
        return Listed(tuple(sorted(state, key=lambda item: (item.created_at, item.draft.name, item.uuid))))


def find_blueprint(state: State, identifier: str) -> Blueprint | Error:
    return next(
        (item for item in state if str(item.uuid) == identifier),
        Error(ErrorKind.NOT_FOUND, f"Blueprint not found: '{identifier}'"),
    )


@dataclass(frozen=True)
class Get:
    identifier: str

    def execute(self, state: State) -> Outcome:
        return find_blueprint(state, self.identifier)


@dataclass(frozen=True)
class DeleteByIdentifier:
    identifier: str

    def execute(self, state: State) -> Outcome:
        match = find_blueprint(state, self.identifier)
        if isinstance(match, Error):
            return match
        return Write(tuple(item for item in state if item.uuid != match.uuid), Deleted(1))


@dataclass(frozen=True)
class DeleteByNames:
    names: tuple[str, ...]

    def execute(self, state: State) -> Outcome:
        existing = frozenset(item.draft.name for item in state)
        unresolved = tuple(name for name in self.names if name not in existing)
        if unresolved:
            return Error(
                ErrorKind.NOT_FOUND,
                "Blueprint names not found: " + json.dumps(unresolved, ensure_ascii=False),
            )
        requested = frozenset(self.names)
        remaining = tuple(item for item in state if item.draft.name not in requested)
        return Write(remaining, Deleted(len(state) - len(remaining)))


def reject_json_constant(value: str) -> None:
    raise ValueError(f"Invalid JSON constant {value}")


def read_create(_args: argparse.Namespace) -> Command | Error:
    try:
        value = json.load(sys.stdin, parse_constant=reject_json_constant)
    except (ValueError, RecursionError) as exc:
        return Error(ErrorKind.VALIDATION, f"Invalid JSON: {exc}")
    draft = parse_draft(value)
    if isinstance(draft, Error):
        return draft
    now = datetime.now(timezone.utc).replace(microsecond=0)
    return Create(Blueprint(uuid4(), now, draft))


def read_delete(args: argparse.Namespace) -> Command:
    if args.names is not None:
        return DeleteByNames(tuple(args.names.split(",")))
    return DeleteByIdentifier(args.identifier)


class InvocationError(Exception):
    pass


class ArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise InvocationError(message)


def parse_arguments(argv: list[str]) -> argparse.Namespace:
    parser = ArgumentParser(allow_abbrev=False, add_help=False)
    parser.add_argument("--data-dir", required=True, type=Path)
    resources = parser.add_subparsers(required=True)
    blueprint = resources.add_parser("blueprint", allow_abbrev=False, add_help=False)
    commands = blueprint.add_subparsers(required=True)
    create = commands.add_parser("create", allow_abbrev=False, add_help=False)
    create.set_defaults(read_command=read_create)
    listing = commands.add_parser("list", allow_abbrev=False, add_help=False)
    listing.set_defaults(read_command=lambda _: ListBlueprints())
    get = commands.add_parser("get", allow_abbrev=False, add_help=False)
    get.add_argument("identifier")
    get.set_defaults(read_command=lambda args: Get(args.identifier))
    delete = commands.add_parser("delete", allow_abbrev=False, add_help=False)
    target = delete.add_mutually_exclusive_group(required=True)
    target.add_argument("identifier", nargs="?")
    target.add_argument("--names")
    delete.set_defaults(read_command=read_delete)
    return parser.parse_args(argv)


def decode_state(payload: str) -> State | Error:
    def decode_blueprint(item: dict) -> Blueprint | Error:
        draft = parse_draft(item)
        if isinstance(draft, Error):
            return draft
        created_at = datetime.strptime(item["created_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        return Blueprint(UUID(item["uuid"]), created_at, draft)

    try:
        value = json.loads(payload, parse_constant=reject_json_constant)
        if not isinstance(value, list):
            return Error(ErrorKind.VALIDATION, "Stored blueprints must be an array")
        entries = tuple(decode_blueprint(item) for item in value)
    except (KeyError, TypeError, ValueError, RecursionError) as exc:
        return Error(ErrorKind.VALIDATION, f"Invalid stored blueprint data: {exc}")
    error = next((entry for entry in entries if isinstance(entry, Error)), None)
    if error is not None:
        return error
    return tuple(entry for entry in entries if isinstance(entry, Blueprint))


def run_command(directory: Path, command: Command) -> Blueprint | Listed | Deleted | Error:
    directory.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(directory / "forge.sqlite3", timeout=30)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("CREATE TABLE IF NOT EXISTS state (id INTEGER PRIMARY KEY, payload TEXT NOT NULL)")
        row = connection.execute("SELECT payload FROM state WHERE id = 1").fetchone()
        state = decode_state(row[0]) if row is not None else ()
        if isinstance(state, Error):
            return state
        outcome = command.execute(state)
        if isinstance(outcome, Write):
            payload = json.dumps(Listed(outcome.state).to_json())
            connection.execute("INSERT OR REPLACE INTO state (id, payload) VALUES (1, ?)", (payload,))
            return outcome.response
        return outcome


def main(argv: list[str]) -> int:
    if hasattr(sys, "set_int_max_str_digits"):
        sys.set_int_max_str_digits(0)
    try:
        args = parse_arguments(argv)
        command = args.read_command(args)
        result = command if isinstance(command, Error) else run_command(args.data_dir, command)
    except (InvocationError, OSError, sqlite3.Error, UnicodeError) as exc:
        result = Error(ErrorKind.VALIDATION, str(exc))
    if isinstance(result, Error):
        print(json.dumps({"error": result.kind.value, "detail": result.detail}))
        return 1
    print(json.dumps(result.to_json()))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
