"""Manage persistent hardware blueprints and allocations from the command line."""

from __future__ import annotations

import fcntl
import json
import os
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import StrEnum
from functools import partial
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import cast
from uuid import UUID, uuid4


class ErrorKind(StrEnum):
    VALIDATION = "validation_error"
    NOT_FOUND = "not_found"
    CONFLICT = "conflict"
    INVALID_OPERATION = "invalid_operation"
    DUPLICATE_ASSIGNMENT = "duplicate_assignment"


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
class AllocationRequest:
    blueprint_name: str


@dataclass(frozen=True)
class Unassigned:
    status: str


@dataclass(frozen=True)
class Assigned:
    status: str
    assignment_id: str


@dataclass(frozen=True)
class Unbound(Unassigned):
    status: str = field(init=False, default="unbound")


@dataclass(frozen=True)
class Bound(Assigned):
    status: str = field(init=False, default="bound")


@dataclass(frozen=True)
class Allocation:
    uuid: UUID
    blueprint_name: str
    requirement_set_index: int
    binding: Unassigned | Assigned
    created_at: datetime


@dataclass(frozen=True)
class ReadAllocationRequest:
    pass


@dataclass(frozen=True)
class ReadBindingRequest:
    pass


class BindingOperation(StrEnum):
    ADD = "add"
    REMOVE = "remove"


@dataclass(frozen=True)
class BindAllocations:
    assignment_id: str
    operations: tuple[tuple[str, BindingOperation], *tuple[tuple[str, BindingOperation], ...]]


@dataclass(frozen=True)
class DeleteAllocationIds:
    identifiers: tuple[str, ...]


@dataclass(frozen=True)
class AssignmentFilter:
    assignment_id: str

    def matches(self, allocation: Allocation) -> bool:
        binding = allocation.binding
        return isinstance(binding, Assigned) and binding.assignment_id == self.assignment_id


@dataclass(frozen=True)
class DeleteAllocationAssignment:
    assignment: AssignmentFilter


@dataclass(frozen=True)
class StatusFilter:
    status: str

    def matches(self, allocation: Allocation) -> bool:
        return allocation.binding.status == self.status


type AllocationFilter = AssignmentFilter | StatusFilter


@dataclass(frozen=True)
class ListAllocations:
    filters: tuple[AllocationFilter, ...]


@dataclass(frozen=True)
class GetAllocation:
    identifier: str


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
type Allocations = tuple[Allocation, ...]
type AllocationQuery = ListAllocations | GetAllocation
type AllocationDeletion = DeleteAllocationIds | DeleteAllocationAssignment
type AllocationCommand = ReadAllocationRequest | ReadBindingRequest | AllocationQuery | AllocationDeletion


@dataclass(frozen=True)
class Deleted:
    count: int


@dataclass(frozen=True)
class Accepted:
    pass


@dataclass(frozen=True)
class AllocationChange:
    state: Allocations
    response: Accepted | Deleted


@dataclass(frozen=True)
class Change:
    state: State
    response: Blueprint | Deleted


@dataclass(frozen=True)
class Invocation:
    data_dir: Path
    command: ReadStdin | Query | Delete | DeleteNames | AllocationCommand


type Response = Blueprint | State | Deleted | Allocation | Allocations | Accepted | Error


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


def parse_allocation_request(raw: object) -> AllocationRequest | Error:
    if not isinstance(raw, dict):
        return Error(ErrorKind.VALIDATION, "Allocation input must be a JSON object")
    blueprint_name = raw.get("blueprint_name")
    if not isinstance(blueprint_name, str) or not blueprint_name:
        return Error(ErrorKind.VALIDATION, "blueprint_name is required and must be a non-empty string")
    return AllocationRequest(blueprint_name)


def parse_binding_request(raw: object) -> BindAllocations | Error:
    if not isinstance(raw, dict):
        return Error(ErrorKind.VALIDATION, "Binding input must be a JSON object")
    assignment_id = raw.get("assignment_id")
    if not isinstance(assignment_id, str) or not assignment_id:
        return Error(ErrorKind.VALIDATION, "assignment_id is required and must be a non-empty string")
    allocations = raw.get("allocations")
    if not isinstance(allocations, dict) or not allocations:
        return Error(ErrorKind.VALIDATION, "allocations is required and must be a non-empty object")

    invalid = next(
        (identifier for identifier, operation in allocations.items() if operation not in ("add", "remove")),
        None,
    )
    if invalid is not None:
        return Error(ErrorKind.INVALID_OPERATION, f"Invalid binding operation for allocation {invalid!r}")
    operations = tuple((identifier, BindingOperation(operation)) for identifier, operation in allocations.items())
    first, *rest = operations
    return BindAllocations(assignment_id, (first, *rest))


def parse_stored_binding(status: str, assignment: str | None) -> Unassigned | Assigned:
    match status, assignment:
        case "bound", str(identifier):
            return Bound(identifier)
        case "unbound", None:
            return Unbound()
        case _, None:
            return Unassigned(status)
        case _, str(identifier):
            return Assigned(status, identifier)


def parse_stored_allocation(raw: object) -> Allocation | Error:
    error = Error(ErrorKind.VALIDATION, "Stored allocation has invalid fields")
    if not isinstance(raw, dict):
        return error
    identifier = raw.get("uuid")
    name = raw.get("blueprint_name")
    index = raw.get("requirement_set_index")
    status = raw.get("binding_status")
    assignment = raw.get("assignment_id")
    timestamp = raw.get("created_at")
    if (
        not isinstance(identifier, str)
        or not isinstance(name, str) or not name
        or type(index) is not int or index < 0
        or not isinstance(status, str)
        or "assignment_id" not in raw
        or (assignment is not None and not isinstance(assignment, str))
        or not isinstance(timestamp, str)
    ):
        return error
    try:
        parsed_uuid = UUID(identifier)
        parsed_time = datetime.fromisoformat(timestamp)
        if parsed_time.tzinfo is None:
            return error
        binding = parse_stored_binding(status, assignment)
        return Allocation(parsed_uuid, name, index, binding, parsed_time.astimezone(UTC))
    except (ValueError, OverflowError):
        return error


def decode_state[T](
    raw: bytes, parse_record: Callable[[object], T | Error], label: str,
) -> tuple[T, ...] | Error:
    decoded = decode_json(raw)
    if isinstance(decoded, Error):
        return decoded
    if not isinstance(decoded, list):
        return Error(ErrorKind.VALIDATION, f"Stored {label} must be an array")

    parsed = tuple(map(parse_record, decoded))
    error = next((item for item in parsed if isinstance(item, Error)), None)
    return error if error is not None else cast(tuple[T, ...], parsed)


def find_blueprint_by_name(state: State, request: AllocationRequest) -> Blueprint | Error:
    name = request.blueprint_name
    return next(
        (blueprint for blueprint in state if blueprint.draft.name == name),
        Error(ErrorKind.NOT_FOUND, f"No blueprint has name {name!r}"),
    )


def allocation_count(requirement: Requirement) -> int:
    if isinstance(requirement, ConstrainedRequirement) and "category=TYPE_A" in requirement.capabilities:
        return 2
    return 1


def allocation_indices(blueprint: Blueprint) -> tuple[int, ...]:
    return tuple(
        index
        for index, requirement in enumerate(blueprint.draft.requirement_sets)
        for _ in range(allocation_count(requirement))
    )


def create_allocations(
    request: AllocationRequest, identities: tuple[tuple[int, UUID], ...], timestamp: datetime,
) -> Allocations:
    return tuple(
        Allocation(identifier, request.blueprint_name, index, Unbound(), timestamp)
        for index, identifier in identities
    )


def query_allocations(allocations: Allocations, command: AllocationQuery) -> Allocation | Allocations | Error:
    match command:
        case ListAllocations(filters):
            matching = (item for item in allocations if all(rule.matches(item) for rule in filters))
            return tuple(sorted(matching, key=lambda item: (item.created_at, str(item.uuid))))
        case GetAllocation(identifier):
            return next(
                (item for item in allocations if str(item.uuid) == identifier),
                Error(ErrorKind.NOT_FOUND, f"No allocation has UUID {identifier!r}"),
            )


def resolve_allocations(allocations: Allocations, identifiers: tuple[str, ...]) -> Error | None:
    existing = frozenset(str(item.uuid) for item in allocations)
    missing = tuple(identifier for identifier in identifiers if identifier not in existing)
    if missing:
        return Error(ErrorKind.NOT_FOUND, f"No allocations match these UUIDs: {json.dumps(missing)}")
    return None


def bind_allocations(allocations: Allocations, request: BindAllocations) -> AllocationChange | Error:
    missing = resolve_allocations(allocations, tuple(identifier for identifier, _ in request.operations))
    if missing is not None:
        return missing

    assignment = AssignmentFilter(request.assignment_id)
    if any(operation is BindingOperation.ADD for _, operation in request.operations) and any(
        isinstance(item.binding, Bound) and assignment.matches(item) for item in allocations
    ):
        return Error(ErrorKind.DUPLICATE_ASSIGNMENT, f"Assignment {request.assignment_id!r} already has bound allocations")

    bindings = {BindingOperation.ADD: Bound(request.assignment_id), BindingOperation.REMOVE: Unbound()}
    updates = {identifier: bindings[operation] for identifier, operation in request.operations}
    updated = tuple(
        replace(item, binding=updates.get(str(item.uuid), item.binding)) for item in allocations
    )
    return AllocationChange(updated, Accepted())


def remove_allocations(allocations: Allocations, matches: Callable[[Allocation], bool]) -> AllocationChange:
    remaining = tuple(item for item in allocations if not matches(item))
    return AllocationChange(remaining, Deleted(len(allocations) - len(remaining)))


def delete_allocations(allocations: Allocations, request: AllocationDeletion) -> AllocationChange | Error:
    match request:
        case DeleteAllocationAssignment(assignment):
            return remove_allocations(allocations, assignment.matches)
        case DeleteAllocationIds(identifiers):
            missing = resolve_allocations(allocations, identifiers)
            if missing is not None:
                return missing
            selected = frozenset(identifiers)
            return remove_allocations(allocations, lambda item: str(item.uuid) in selected)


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


def encode_allocation(allocation: Allocation) -> dict[str, object]:
    binding = allocation.binding
    return {
        "uuid": str(allocation.uuid),
        "blueprint_name": allocation.blueprint_name,
        "requirement_set_index": allocation.requirement_set_index,
        "binding_status": binding.status,
        "assignment_id": binding.assignment_id if isinstance(binding, Assigned) else None,
        "created_at": allocation.created_at.isoformat(timespec="seconds").replace("+00:00", "Z"),
    }


def encode_response(result: Response) -> object:
    match result:
        case Blueprint():
            return encode_blueprint(result)
        case Allocation():
            return encode_allocation(result)
        case Deleted(count):
            return {"deleted": count}
        case Accepted():
            return {"status": "accepted"}
        case Error(kind, detail):
            return {"error": kind, "detail": detail}
        case tuple():
            return tuple(map(encode_response, result))


def parse_allocation_filters(arguments: tuple[str, ...]) -> ListAllocations | Error:
    filters: tuple[AllocationFilter, ...] = ()
    remaining = arguments
    while remaining:
        option, separator, value = remaining[0].partition("=")
        if option not in ("--assignment", "--status"):
            return Error(ErrorKind.VALIDATION, f"Unknown allocation list option {option!r}")
        if separator:
            remaining = remaining[1:]
        else:
            if len(remaining) < 2:
                return Error(ErrorKind.VALIDATION, f"{option} requires a value")
            value = remaining[1]
            remaining = remaining[2:]
        rule = AssignmentFilter(value) if option == "--assignment" else StatusFilter(value)
        filters += (rule,)
    return ListAllocations(filters)


def parse_allocation_deletion(arguments: tuple[str, ...]) -> AllocationDeletion | Error:
    error = Error(ErrorKind.VALIDATION, "Allocation delete requires exactly one of --assignment or --ids")
    match arguments:
        case (argument,) if "=" in argument:
            option, _, value = argument.partition("=")
        case (option, value) if not value.startswith("--"):
            pass
        case _:
            return error

    match option:
        case "--assignment":
            return DeleteAllocationAssignment(AssignmentFilter(value))
        case "--ids":
            return DeleteAllocationIds(tuple(value.split(",")))
        case _:
            return error


def parse_allocation_command(command: tuple[str, ...]) -> AllocationCommand | Error:
    match command:
        case ("create",):
            return ReadAllocationRequest()
        case ("list", *filters):
            return parse_allocation_filters(tuple(filters))
        case ("get", identifier) | ("get", "--", identifier):
            return GetAllocation(identifier)
        case ("bind",):
            return ReadBindingRequest()
        case ("delete", *options):
            return parse_allocation_deletion(tuple(options))
        case _:
            return Error(ErrorKind.VALIDATION, "Expected allocation create, list, get <uuid>, bind, or delete")


def parse_allocation_invocation(command: str, options: tuple[str, ...]) -> Invocation | Error:
    for index, option in enumerate(options):
        match option.partition("="):
            case ("--data-dir", "=", directory):
                remaining = options[:index] + options[index + 1:]
            case ("--data-dir", "", "") if index + 1 < len(options):
                directory = options[index + 1]
                remaining = options[:index] + options[index + 2:]
            case _:
                continue
        return parse_invocation(("--data-dir", directory, "allocation", command, *remaining))
    return Error(ErrorKind.VALIDATION, "--data-dir requires a path")


def parse_invocation(arguments: tuple[str, ...]) -> Invocation | Error:
    match arguments:
        case ("--data-dir", directory, ("blueprint" | "allocation") as resource, *command):
            pass
        case (option, ("blueprint" | "allocation") as resource, *command) if option.startswith("--data-dir="):
            directory = option.removeprefix("--data-dir=")
        case ("allocation", ("bind" | "delete") as action, *options):
            return parse_allocation_invocation(action, tuple(options))
        case _:
            return Error(ErrorKind.VALIDATION, "Expected --data-dir <path> blueprint <command>")

    if not directory:
        return Error(ErrorKind.VALIDATION, "--data-dir requires a path")

    data_dir = Path(directory)
    if resource == "allocation":
        allocation_command = parse_allocation_command(tuple(command))
        return allocation_command if isinstance(allocation_command, Error) else Invocation(data_dir, allocation_command)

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


def read_state[T](
    path: Path, parse_record: Callable[[object], T | Error], label: str,
) -> tuple[T, ...] | Error:
    try:
        return decode_state(path.read_bytes(), parse_record, label)
    except FileNotFoundError:
        return ()


def write_state[T](
    path: Path, state: tuple[T, ...], encode_record: Callable[[T], dict[str, object]],
) -> None:
    data = json.dumps(tuple(map(encode_record, state)))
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


@contextmanager
def lock_data_dir(directory: Path) -> Iterator[None]:
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / ".forge.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def run_mutation(path: Path, command: Mutation) -> Blueprint | Deleted | Error:
    with lock_data_dir(path.parent):
        state = read_state(path, parse_stored_blueprint, "blueprints")
        if isinstance(state, Error):
            return state
        result = mutate(state, command)
        if isinstance(result, Error):
            return result
        write_state(path, result.state, encode_blueprint)
        return result.response


def read_stdin[T](parse: Callable[[object], T | Error]) -> T | Error:
    decoded = decode_json(sys.stdin.buffer.read())
    return decoded if isinstance(decoded, Error) else parse(decoded)


def run_allocation_create(blueprint_path: Path, allocation_path: Path) -> Allocations | Error:
    request = read_stdin(parse_allocation_request)
    if isinstance(request, Error):
        return request

    with lock_data_dir(allocation_path.parent):
        blueprints = read_state(blueprint_path, parse_stored_blueprint, "blueprints")
        if isinstance(blueprints, Error):
            return blueprints
        blueprint = find_blueprint_by_name(blueprints, request)
        if isinstance(blueprint, Error):
            return blueprint
        allocations = read_state(allocation_path, parse_stored_allocation, "allocations")
        if isinstance(allocations, Error):
            return allocations

        timestamp = datetime.now(UTC).replace(microsecond=0)
        identities = tuple((index, uuid4()) for index in allocation_indices(blueprint))
        created = create_allocations(request, identities, timestamp)
        write_state(allocation_path, allocations + created, encode_allocation)
        return created


def run_allocation_mutation(
    path: Path, change: Callable[[Allocations], AllocationChange | Error],
) -> Accepted | Deleted | Error:
    with lock_data_dir(path.parent):
        allocations = read_state(path, parse_stored_allocation, "allocations")
        if isinstance(allocations, Error):
            return allocations
        result = change(allocations)
        if isinstance(result, Error):
            return result
        if result.state != allocations:
            write_state(path, result.state, encode_allocation)
        return result.response


def run(invocation: Invocation) -> Response:
    path = invocation.data_dir / "blueprints.json"
    allocation_path = invocation.data_dir / "allocations.json"
    command = invocation.command
    if isinstance(command, ReadAllocationRequest):
        return run_allocation_create(path, allocation_path)
    if isinstance(command, ReadBindingRequest):
        request = read_stdin(parse_binding_request)
        if isinstance(request, Error):
            return request
        return run_allocation_mutation(allocation_path, partial(bind_allocations, request=request))
    if isinstance(command, (DeleteAllocationIds, DeleteAllocationAssignment)):
        return run_allocation_mutation(allocation_path, partial(delete_allocations, request=command))
    if isinstance(command, (ListAllocations, GetAllocation)):
        allocations = read_state(allocation_path, parse_stored_allocation, "allocations")
        return allocations if isinstance(allocations, Error) else query_allocations(allocations, command)
    if isinstance(command, ReadStdin):
        draft = read_stdin(parse_draft)
        if isinstance(draft, Error):
            return draft
        timestamp = datetime.now(UTC).replace(microsecond=0)
        return run_mutation(path, Create(Blueprint(uuid4(), timestamp, draft)))
    if isinstance(command, (Delete, DeleteNames)):
        return run_mutation(path, command)
    state = read_state(path, parse_stored_blueprint, "blueprints")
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
