import argparse
import json
import sqlite3
import sys
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Protocol, TypeVar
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


class BindingStatus(str, Enum):
    UNBOUND = "unbound"


@dataclass(frozen=True)
class Allocation:
    uuid: UUID
    blueprint_name: str
    requirement_set_index: int
    created_at: datetime

    binding_status: BindingStatus = field(default=BindingStatus.UNBOUND, init=False)
    assignment_id: None = field(default=None, init=False)

    def to_json(self) -> dict:
        return {
            "uuid": str(self.uuid),
            "blueprint_name": self.blueprint_name,
            "requirement_set_index": self.requirement_set_index,
            "binding_status": self.binding_status.value,
            "assignment_id": self.assignment_id,
            "created_at": self.created_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        }


Blueprints = tuple[Blueprint, ...]
Allocations = tuple[Allocation, ...]


@dataclass(frozen=True)
class State:
    blueprints: Blueprints
    allocations: Allocations


@dataclass(frozen=True)
class Listed:
    blueprints: Blueprints

    def to_json(self) -> list[dict]:
        return [item.to_json() for item in self.blueprints]


@dataclass(frozen=True)
class Deleted:
    count: int

    def to_json(self) -> dict:
        return {"deleted": self.count}


@dataclass(frozen=True)
class Write:
    blueprints: Blueprints
    response: Blueprint | Deleted


@dataclass(frozen=True)
class ListedAllocations:
    allocations: Allocations

    def to_json(self) -> list[dict]:
        return [item.to_json() for item in self.allocations]


@dataclass(frozen=True)
class WriteAllocations:
    allocations: Allocations
    response: ListedAllocations


@dataclass(frozen=True)
class AllocationPlan:
    blueprint_name: str
    requirement_set_indices: tuple[int, ...]

    def create(
        self, existing: Allocations, identifiers: tuple[UUID, ...], created_at: datetime
    ) -> WriteAllocations | Error:
        if len(identifiers) != len(self.requirement_set_indices):
            return Error(ErrorKind.VALIDATION, "Allocation plan requires one UUID per allocation")
        created = tuple(
            Allocation(identifier, self.blueprint_name, index, created_at)
            for identifier, index in zip(identifiers, self.requirement_set_indices)
        )
        return WriteAllocations(existing + created, ListedAllocations(created))


Response = Blueprint | Listed | Deleted | Allocation | ListedAllocations
Outcome = Response | Write | AllocationPlan | Error


class Command(Protocol):
    def execute(self, state: State) -> Outcome: ...


@dataclass(frozen=True)
class Create:
    blueprint: Blueprint

    def execute(self, state: State) -> Outcome:
        name = self.blueprint.draft.name
        if any(item.draft.name == name for item in state.blueprints):
            return Error(ErrorKind.CONFLICT, f"Blueprint name already exists: '{name}'")
        return Write((*state.blueprints, self.blueprint), self.blueprint)


@dataclass(frozen=True)
class ListBlueprints:
    def execute(self, state: State) -> Outcome:
        return Listed(tuple(sorted(
            state.blueprints, key=lambda item: (item.created_at, item.draft.name, item.uuid)
        )))


def find_blueprint(blueprints: Blueprints, identifier: str) -> Blueprint | Error:
    return next(
        (item for item in blueprints if str(item.uuid) == identifier),
        Error(ErrorKind.NOT_FOUND, f"Blueprint not found: '{identifier}'"),
    )


@dataclass(frozen=True)
class Get:
    identifier: str

    def execute(self, state: State) -> Outcome:
        return find_blueprint(state.blueprints, self.identifier)


@dataclass(frozen=True)
class DeleteByIdentifier:
    identifier: str

    def execute(self, state: State) -> Outcome:
        match = find_blueprint(state.blueprints, self.identifier)
        if isinstance(match, Error):
            return match
        return Write(tuple(item for item in state.blueprints if item.uuid != match.uuid), Deleted(1))


@dataclass(frozen=True)
class DeleteByNames:
    names: tuple[str, ...]

    def execute(self, state: State) -> Outcome:
        existing = frozenset(item.draft.name for item in state.blueprints)
        unresolved = tuple(name for name in self.names if name not in existing)
        if unresolved:
            return Error(
                ErrorKind.NOT_FOUND,
                "Blueprint names not found: " + json.dumps(unresolved, ensure_ascii=False),
            )
        requested = frozenset(self.names)
        remaining = tuple(item for item in state.blueprints if item.draft.name not in requested)
        return Write(remaining, Deleted(len(state.blueprints) - len(remaining)))


def allocation_count(requirement: Requirement) -> int:
    if isinstance(requirement, ConstrainedRequirement) and "category=TYPE_A" in requirement.capabilities:
        return 2
    return 1


@dataclass(frozen=True)
class CreateAllocations:
    blueprint_name: str

    def execute(self, state: State) -> Outcome:
        blueprint = next((item for item in state.blueprints if item.draft.name == self.blueprint_name), None)
        if blueprint is None:
            return Error(ErrorKind.NOT_FOUND, f"Blueprint not found: '{self.blueprint_name}'")
        indices = tuple(
            index
            for index, requirement in enumerate(blueprint.draft.requirement_sets)
            for _ in range(allocation_count(requirement))
        )
        return AllocationPlan(self.blueprint_name, indices)


@dataclass(frozen=True)
class ListAllocations:
    filters: tuple[Callable[[Allocation], bool], ...]

    def execute(self, state: State) -> Outcome:
        matches = (item for item in state.allocations if all(match(item) for match in self.filters))
        return ListedAllocations(tuple(sorted(matches, key=lambda item: (item.created_at, item.uuid))))


@dataclass(frozen=True)
class GetAllocation:
    identifier: str

    def execute(self, state: State) -> Outcome:
        return next(
            (item for item in state.allocations if str(item.uuid) == self.identifier),
            Error(ErrorKind.NOT_FOUND, f"Allocation not found: '{self.identifier}'"),
        )


def parse_create_allocations(value: object) -> CreateAllocations | Error:
    if not isinstance(value, dict):
        return Error(ErrorKind.VALIDATION, "Allocation input must be a JSON object")
    name = value.get("blueprint_name")
    if not isinstance(name, str) or not name:
        return Error(ErrorKind.VALIDATION, "blueprint_name must be present and a non-empty string")
    return CreateAllocations(name)


def reject_json_constant(value: str) -> None:
    raise ValueError(f"Invalid JSON constant {value}")


Parsed = TypeVar("Parsed")


def parse_payload(payload: str, parse: Callable[[object], Parsed | Error]) -> Parsed | Error:
    try:
        value = json.loads(payload, parse_constant=reject_json_constant)
    except (ValueError, RecursionError) as exc:
        return Error(ErrorKind.VALIDATION, f"Invalid JSON: {exc}")
    return parse(value)


def read_create(_args: argparse.Namespace) -> Command | Error:
    draft = parse_payload(sys.stdin.read(), parse_draft)
    if isinstance(draft, Error):
        return draft
    now = datetime.now(timezone.utc).replace(microsecond=0)
    return Create(Blueprint(uuid4(), now, draft))


def read_delete(args: argparse.Namespace) -> Command:
    if args.names is not None:
        return DeleteByNames(tuple(args.names.split(",")))
    return DeleteByIdentifier(args.identifier)


def read_create_allocations(_args: argparse.Namespace) -> Command | Error:
    return parse_payload(sys.stdin.read(), parse_create_allocations)


def read_list_allocations(args: argparse.Namespace) -> Command:
    assignment, status = args.assignment, args.status
    by_assignment = () if assignment is None else (lambda item: item.assignment_id == assignment,)
    by_status = () if status is None else (lambda item: item.binding_status.value == status,)
    return ListAllocations(by_assignment + by_status)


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

    allocation = resources.add_parser("allocation", allow_abbrev=False, add_help=False)
    allocation_commands = allocation.add_subparsers(required=True)
    allocation_create = allocation_commands.add_parser("create", allow_abbrev=False, add_help=False)
    allocation_create.set_defaults(read_command=read_create_allocations)
    allocation_list = allocation_commands.add_parser("list", allow_abbrev=False, add_help=False)
    allocation_list.add_argument("--assignment")
    allocation_list.add_argument("--status")
    allocation_list.set_defaults(read_command=read_list_allocations)
    allocation_get = allocation_commands.add_parser("get", allow_abbrev=False, add_help=False)
    allocation_get.add_argument("identifier")
    allocation_get.set_defaults(read_command=lambda args: GetAllocation(args.identifier))
    return parser.parse_args(argv)


def decode_blueprints(payload: str) -> Blueprints | Error:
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


def parse_allocation(value: object) -> Allocation | Error:
    if not isinstance(value, dict):
        return Error(ErrorKind.VALIDATION, "Stored allocation must be an object")
    identifier = value.get("uuid")
    name = value.get("blueprint_name")
    index = value.get("requirement_set_index")
    created_at = value.get("created_at")
    if (
        not isinstance(identifier, str)
        or not isinstance(name, str) or not name
        or type(index) is not int or index < 0
        or not isinstance(created_at, str)
        or value.get("binding_status") != BindingStatus.UNBOUND.value
        or "assignment_id" not in value or value["assignment_id"] is not None
    ):
        return Error(ErrorKind.VALIDATION, "Invalid stored allocation fields")
    try:
        timestamp = datetime.strptime(created_at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        return Allocation(UUID(identifier), name, index, timestamp)
    except ValueError as exc:
        return Error(ErrorKind.VALIDATION, f"Invalid stored allocation data: {exc}")


def parse_allocations(value: object) -> Allocations | Error:
    if not isinstance(value, list):
        return Error(ErrorKind.VALIDATION, "Stored allocations must be an array")
    entries = tuple(map(parse_allocation, value))
    error = next((item for item in entries if isinstance(item, Error)), None)
    if error is not None:
        return error
    return tuple(item for item in entries if isinstance(item, Allocation))


def store_payload(connection: sqlite3.Connection, key: int, payload: list[dict]) -> None:
    connection.execute("INSERT OR REPLACE INTO state (id, payload) VALUES (?, ?)", (key, json.dumps(payload)))


def run_command(directory: Path, command: Command) -> Response | Error:
    directory.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(directory / "forge.sqlite3", timeout=30)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("CREATE TABLE IF NOT EXISTS state (id INTEGER PRIMARY KEY, payload TEXT NOT NULL)")
        blueprint_row = connection.execute("SELECT payload FROM state WHERE id = 1").fetchone()
        blueprints = decode_blueprints(blueprint_row[0]) if blueprint_row is not None else ()
        if isinstance(blueprints, Error):
            return blueprints
        allocation_row = connection.execute("SELECT payload FROM state WHERE id = 2").fetchone()
        allocations = parse_payload(allocation_row[0], parse_allocations) if allocation_row is not None else ()
        if isinstance(allocations, Error):
            return allocations
        outcome = command.execute(State(blueprints, allocations))
        if isinstance(outcome, Write):
            store_payload(connection, 1, Listed(outcome.blueprints).to_json())
            return outcome.response
        if isinstance(outcome, AllocationPlan):
            identifiers = tuple(uuid4() for _ in outcome.requirement_set_indices)
            now = datetime.now(timezone.utc).replace(microsecond=0)
            write = outcome.create(allocations, identifiers, now)
            if isinstance(write, Error):
                return write
            store_payload(connection, 2, ListedAllocations(write.allocations).to_json())
            return write.response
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
